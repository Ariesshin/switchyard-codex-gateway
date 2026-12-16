// Local regression additions for switchyard-translation 0.2.0 (Apache-2.0).
// Appended to tests/stream_translation.rs by the rebuild script.
#[test]
fn fidelity_responses_shorthand_is_a_message_not_an_unknown_item() -> TestResult {
    let engine = TranslationEngine::default();
    let body = json!({"model": "fixture", "input": [{"role": "user", "content": [
        {"type": "input_text", "text": "SHORTHAND_TEXT"},
        {"type": "input_image", "image_url": "https://never-fetch.invalid/image"}
    ]}]});
    let translated = engine.translate_request(
        WireFormat::OpenAiResponses,
        WireFormat::OpenAiChat,
        &body,
        &switchyard_translation::TranslationPolicy::default(),
    )?;
    let msg = &translated.body["messages"][0];
    assert_eq!(msg["role"], "user");
    assert_eq!(msg["content"][0]["text"], "SHORTHAND_TEXT");
    assert_eq!(msg["content"][1]["image_url"]["url"], "https://never-fetch.invalid/image");
    Ok(())
}

#[test]
fn fidelity_tool_result_images_preserved_across_all_nine_pairs() -> TestResult {
    let engine=TranslationEngine::default();
    let formats=[WireFormat::OpenAiChat,WireFormat::OpenAiResponses,WireFormat::AnthropicMessages];
    let body=json!({"model":"fixture","messages":[
        {"role":"user","content":"Read the screenshot from the tool."},
        {"role":"assistant","content":"I will read it.","tool_calls":[{"id":"call_image","type":"function","function":{"name":"screenshot","arguments":"{}"}}]},
        {"role":"tool","tool_call_id":"call_image","content":[{"type":"text","text":"TOOL_IMAGE_SENTINEL"},{"type":"image_url","image_url":{"url":"data:image/png;base64,VE9PTF9JTUFHRV9CWVRFUw=="}}]}
    ]});
    for source in formats {
        for target in formats {
            let policy=switchyard_translation::TranslationPolicy::default();
            let first=engine.translate_request(WireFormat::OpenAiChat,source,&body,&policy)?.body;
            let out=engine.translate_request(source,target,&first,&policy)?.body;
            let serialized=serde_json::to_string(&out)?;
            assert!(serialized.contains("VE9PTF9JTUFHRV9CWVRFUw=="),"{source:?} -> {target:?} lost tool image: {serialized}");
            assert!(serialized.contains("TOOL_IMAGE_SENTINEL"));
            assert!(serialized.contains("call_image"));
            fn has_image(value:&serde_json::Value)->bool {
                match value {
                    serde_json::Value::Object(o)=>{
                        if o.get("type").and_then(serde_json::Value::as_str).is_some_and(|s| s=="image"||s=="image_url"||s=="input_image") {return true;}
                        o.values().any(has_image)
                    },
                    serde_json::Value::Array(a)=>a.iter().any(has_image),
                    _=>false,
                }
            }
            assert!(has_image(&out),"{source:?} -> {target:?} image serialized as text");
            fn has_data_url_in_anthropic_url(value:&serde_json::Value)->bool {
                match value {
                    serde_json::Value::Object(o)=>{
                        if o.get("type").and_then(serde_json::Value::as_str)==Some("url") && o.get("url").and_then(serde_json::Value::as_str).is_some_and(|u|u.starts_with("data:")) {return true;}
                        o.values().any(has_data_url_in_anthropic_url)
                    },
                    serde_json::Value::Array(a)=>a.iter().any(has_data_url_in_anthropic_url),
                    _=>false,
                }
            }
            if target==WireFormat::AnthropicMessages {assert!(!has_data_url_in_anthropic_url(&out),"base64 image misencoded as Anthropic URL");}
        }
    }
    Ok(())
}
#[test]
fn fidelity_responses_failed_propagates_error_to_all_target_protocols() -> TestResult {
    let engine=TranslationEngine::default();
    for target in [WireFormat::OpenAiChat,WireFormat::OpenAiResponses,WireFormat::AnthropicMessages] {
        let mut state=StreamTranslationState::new(WireFormat::OpenAiResponses,target);
        let event=json!({"type":"response.failed","response":{"status":"failed","error":{"code":"server_error","message":"synthetic503"}}});
        let converted=engine.translate_event(&mut state,WireFormat::OpenAiResponses,target,&event)?;
        assert!(serde_json::to_string(&converted)?.contains("synthetic503"));
        assert!(state.errored);
        assert!(engine.finish_stream(&mut state,target)?.is_empty());
    }
    Ok(())
}

#[test]
fn fidelity_responses_incomplete_reasons_not_conflated() -> TestResult {
    let engine=TranslationEngine::default();
    for (reason,expected) in [("max_output_tokens",Some("length")),("content_filter",Some("content_filter")),("unknown_reason",None)] {
        let mut state=StreamTranslationState::new(WireFormat::OpenAiResponses,WireFormat::OpenAiChat);
        let event=json!({"type":"response.incomplete","response":{"incomplete_details":{"reason":reason}}});
        let out=engine.translate_event(&mut state,WireFormat::OpenAiResponses,WireFormat::OpenAiChat,&event)?;
        if let Some(expected)=expected {assert_eq!(out[0]["choices"][0]["finish_reason"],expected);} else {assert!(state.errored);}
    }
    Ok(())
}

#[test]
fn fidelity_clean_eof_without_native_terminal_is_error_for_all_formats() -> TestResult {
    use futures::{executor::block_on, stream, StreamExt};
    let fixtures = [
        (WireFormat::OpenAiChat, json!({"id":"x","choices":[{"index":0,"delta":{"content":"partial"}}]}), json!({"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]})),
        (WireFormat::OpenAiResponses, json!({"type":"response.output_text.delta","delta":"partial"}), json!({"type":"response.completed","response":{"output":[]}})),
        (WireFormat::AnthropicMessages, json!({"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"partial"}}), json!({"type":"message_stop"})),
    ];
    for (format, partial, terminal) in fixtures {
        for complete in [false, true] {
            let mut raw = format!("data: {}\n\n", partial);
            if complete { raw.push_str(&format!("data: {}\n\n",terminal)); }
            raw.push_str("data: [DONE]\n\n");
            let source=stream::iter(vec![Ok::<_,switchyard_protocol::LlmClientError>(raw.into_bytes())]);
            let decoded=block_on(switchyard_translation::decode_stream(source,format)?.collect::<Vec<_>>());
            let has_error=decoded.iter().any(|event| event.as_ref().is_ok_and(|e| e.normalized().iter().any(|c|matches!(c,LlmResponseChunk::StreamError{..}))));
            assert_eq!(has_error,!complete,"{format:?} complete={complete}");
        }
    }
    Ok(())
}

#[test]
fn fidelity_anthropic_reason_delta_is_not_completion_until_message_stop() -> TestResult {
    use futures::{executor::block_on, stream, StreamExt};
    for complete in [false, true] {
        let mut events = vec![
            json!({"type":"message_start","message":{"id":"msg_t","model":"fixture","content":[]}}),
            json!({"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":1}}),
        ];
        if complete { events.push(json!({"type":"message_stop"})); }
        let raw=events.iter().map(|e|format!("data: {e}\n\n")).collect::<String>();
        let bytes=stream::iter(vec![Ok::<_,switchyard_protocol::LlmClientError>(raw.into_bytes())]);
        let output=block_on(switchyard_translation::decode_stream(bytes,WireFormat::AnthropicMessages)?.collect::<Vec<_>>());
        let stops=output.iter().filter_map(|e|e.as_ref().ok()).flat_map(|e|e.normalized()).filter(|c|matches!(c,LlmResponseChunk::MessageStop{..})).count();
        assert_eq!(stops,usize::from(complete));
    }
    Ok(())
}
#[test]
fn fidelity_request_matrix_all_nine_protocol_pairs() -> TestResult {
    let engine = TranslationEngine::default();
    let formats = [WireFormat::OpenAiChat, WireFormat::OpenAiResponses, WireFormat::AnthropicMessages];
    let original = json!({"model":"fixture","messages":[
        {"role":"system","content":"SENTINEL_SYSTEM"},
        {"role":"user","content":"SENTINEL_USER"},
        {"role":"assistant","content":"SENTINEL_ASSISTANT","tool_calls":[{"id":"call_matrix","type":"function","function":{"name":"read","arguments":"{\"n\":2}"}}]},
        {"role":"tool","tool_call_id":"call_matrix","content":"SENTINEL_RESULT"}
    ],"tools":[{"type":"function","function":{"name":"read","parameters":{"type":"object","properties":{"n":{"type":"integer"}}}}}]});
    for source in formats {
        for target in formats {
            let policy = switchyard_translation::TranslationPolicy::default();
            let source_body = engine.translate_request(WireFormat::OpenAiChat,source,&original,&policy)?.body;
            let converted = engine.translate_request(source,target,&source_body,&policy)?.body;
            let serialized = serde_json::to_string(&converted)?;
            for sentinel in ["SENTINEL_SYSTEM","SENTINEL_USER","SENTINEL_ASSISTANT","SENTINEL_RESULT","call_matrix"] {
                assert!(serialized.contains(sentinel), "{source:?} -> {target:?} lost {sentinel}");
            }
            let back = engine.translate_request(target,WireFormat::OpenAiChat,&converted,&policy)?.body;
            let msgs = back["messages"].as_array().unwrap();
            let calls: Vec<_> = msgs.iter().flat_map(|m|m["tool_calls"].as_array().into_iter().flatten()).collect();
            assert_eq!(calls.len(),1,"{source:?} -> {target:?}");
            assert_eq!(calls[0]["id"],"call_matrix");
            assert_eq!(serde_json::from_str::<serde_json::Value>(calls[0]["function"]["arguments"].as_str().unwrap())?,json!({"n":2}));
        }
    }
    Ok(())
}

#[test]
fn fidelity_stream_matrix_all_nine_protocol_pairs() -> TestResult {
    let engine = TranslationEngine::default();
    let formats = [WireFormat::OpenAiChat, WireFormat::OpenAiResponses, WireFormat::AnthropicMessages];
    for source in formats {
        for target in formats {
            // Build a complete provider-native stream through the public codec.
            let chunks = vec![
                LlmResponseChunk::MessageStart{id:Some("msg_matrix".into()),model:Some("fixture".into())},
                LlmResponseChunk::TextDelta{index:0,text:"SENTINEL_STREAM".into()},
                LlmResponseChunk::ToolCallDelta{index:1,id:Some("call_matrix".into()),name:Some("read".into()),arguments_delta:Some("{\"n\":".into())},
                LlmResponseChunk::ToolCallDelta{index:1,id:None,name:None,arguments_delta:Some("2}".into())},
                LlmResponseChunk::MessageStop{reason:Some("tool_use".into())},
            ];
            let mut source_state=StreamTranslationState::new(source,source);
            let mut native=Vec::new();
            for chunk in chunks {
                native.extend(switchyard_translation::encode_stream_event(&mut source_state,source,chunk));
            }
            native.extend(engine.finish_stream(&mut source_state,source)?);
            let mut dec=StreamTranslationState::new(source,target);
            let mut enc=StreamTranslationState::new(source,target);
            let mut converted=Vec::new();
            for event in native {
                let preserved=engine.decode_stream_event(&mut dec,source,event)?;
                converted.extend(engine.encode_stream_event(&mut enc,target,preserved)?);
            }
            converted.extend(engine.finish_stream(&mut enc,target)?);
            let mut verify=StreamTranslationState::new(target,target);
            let mut text=String::new();let mut arguments=String::new();let mut names=Vec::new();let mut ids=Vec::new();let mut reasons=Vec::new();
            for event in converted {
                for chunk in decode_stream_event(&mut verify,target,&event) {
                    match chunk {
                        LlmResponseChunk::TextDelta{text:t,..}=>text.push_str(&t),
                        LlmResponseChunk::ToolCallDelta{name,id,arguments_delta,..}=>{if let Some(n)=name{names.push(n)}if let Some(i)=id{ids.push(i)}if let Some(a)=arguments_delta{arguments.push_str(&a)}},
                        LlmResponseChunk::MessageStop{reason}=>reasons.push(reason),
                        _=>{}
                    }
                }
            }
            assert_eq!(text,"SENTINEL_STREAM","{source:?} -> {target:?}");
            assert_eq!(arguments,"{\"n\":2}","{source:?} -> {target:?}");
            assert_eq!(names,vec!["read"]);assert_eq!(ids,vec!["call_matrix"]);
            assert!(reasons.iter().any(|r|r.as_deref()==Some("tool_use")||r.as_deref()==Some("tool_calls")),"{source:?} -> {target:?}: {reasons:?}");
        }
    }
    Ok(())
}
#[test]
fn fidelity_responses_separate_decoder_state_does_not_duplicate_arguments() -> TestResult {
    let engine = TranslationEngine::default();
    for initial in ["", "{\"n\":"] {
        let mut decode_state = StreamTranslationState::new(WireFormat::OpenAiResponses, WireFormat::OpenAiChat);
        let mut encode_state = StreamTranslationState::new(WireFormat::OpenAiResponses, WireFormat::OpenAiChat);
        let delta = if initial.is_empty() { "{\"n\":2}" } else { "2}" };
        let events = [
            json!({"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc_test","call_id":"call_test","name":"read","arguments":initial}}),
            json!({"type":"response.function_call_arguments.delta","output_index":1,"delta":delta}),
            json!({"type":"response.output_item.done","output_index":1,"item":{"type":"function_call","arguments":"{\"n\":2}"}}),
            json!({"type":"response.completed","response":{"status":"completed","output":[]}}),
        ];
        let mut output = Vec::new();
        for event in events {
            let decoded = engine.decode_stream_event(&mut decode_state, WireFormat::OpenAiResponses, event)?;
            output.extend(engine.encode_stream_event(&mut encode_state, WireFormat::OpenAiChat, decoded)?);
        }
        let args: String = output.iter().filter_map(|v|v["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"].as_str()).collect();
        assert_eq!(args, "{\"n\":2}");
        assert_eq!(output.last().unwrap()["choices"][0]["finish_reason"], "tool_calls");
    }
    Ok(())
}

#[test]
fn fidelity_responses_final_only_and_partial_arguments_emit_only_missing_suffix() -> TestResult {
    let engine = TranslationEngine::default();
    for delta in ["", "{\"n\":"] {
        let mut state = StreamTranslationState::new(WireFormat::OpenAiResponses, WireFormat::OpenAiChat);
        let mut output = Vec::new();
        for event in [
            json!({"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","call_id":"call_test","name":"read","arguments":""}}),
            json!({"type":"response.function_call_arguments.delta","output_index":0,"delta":delta}),
            json!({"type":"response.output_item.done","output_index":0,"item":{"type":"function_call","arguments":"{\"n\":2}"}}),
        ] {
            output.extend(engine.translate_event(&mut state,WireFormat::OpenAiResponses,WireFormat::OpenAiChat,&event)?);
        }
        let args: String = output.iter().filter_map(|v|v["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"].as_str()).collect();
        assert_eq!(args,"{\"n\":2}");
    }
    Ok(())
}

#[test]
fn fidelity_mixed_assistant_history_preserves_text_and_original_order() -> TestResult {
    let engine = TranslationEngine::default();
    let body = json!({"model":"fixture","messages":[
        {"role":"system","content":"SYSTEM"},
        {"role":"user","content":"USER"},
        {"role":"assistant","content":"ALREADY SAID","tool_calls":[{"id":"call_test","type":"function","function":{"name":"read","arguments":"{\"n\":2}"}}]},
        {"role":"tool","tool_call_id":"call_test","content":"TOOL RESULT"}
    ]});
    let output = engine.translate_request(WireFormat::OpenAiChat,WireFormat::OpenAiResponses,&body,&switchyard_translation::TranslationPolicy::default())?.body;
    assert_eq!(output["instructions"],"SYSTEM");
    let input = output["input"].as_array().unwrap();
    let text_index = input.iter().position(|item|item["role"]=="assistant"&&item["content"]=="ALREADY SAID").expect("mixed assistant text missing");
    let call_index = input.iter().position(|item|item["type"]=="function_call").unwrap();
    let result_index = input.iter().position(|item|item["type"]=="function_call_output"&&item["output"]=="TOOL RESULT").unwrap();
    assert!(text_index<call_index&&call_index<result_index);
    Ok(())
}
