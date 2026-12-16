//! One local, signal-only selection using the original Switchyard 0.2.0 scorer.
//! No targets, credentials, classifier, sockets or user text in the result.
use std::{env, io::{self, Read}, process::ExitCode};
use libsy::{DecisionSource, PickOutcome, PickerMode, Tier, ToolSignals, pick_tier};
use serde_json::{Value, json};
use switchyard_protocol::{ContentBlock, Request};
use switchyard_translation::{WireFormat, decode_request};

const WINDOW: usize = 3;
const THRESHOLD: f64 = 0.5;
const MAX_BYTES: usize = 32 * 1024 * 1024;

fn images(blocks: &[ContentBlock]) -> usize {
    blocks.iter().map(|block| match block {
        ContentBlock::Image { .. } => 1,
        ContentBlock::ToolResult(output) => images(&output.content),
        _ => 0,
    }).sum()
}

fn select() -> Option<Value> {
    let mut args = env::args_os().skip(1);
    let format = match args.next()?.to_str()? {
        "/v1/chat/completions" => WireFormat::OpenAiChat,
        "/v1/messages" => WireFormat::AnthropicMessages,
        "/v1/responses" => WireFormat::OpenAiResponses,
        _ => return None,
    };
    let mode = match args.next()?.to_str()? {
        "efficient" => PickerMode::EfficientFirst,
        "capable" => PickerMode::CapableFirst,
        _ => return None,
    };
    if args.next().is_some() { return None; }
    let mut input = Vec::new();
    io::stdin().lock().take(MAX_BYTES as u64 + 1).read_to_end(&mut input).ok()?;
    if input.len() > MAX_BYTES { return None; }
    let body: Value = serde_json::from_slice(&input).ok()?;
    let llm_request = decode_request(format, &body).ok()?;
    let image_count: usize = llm_request.messages.iter().map(|m| images(&m.content)).sum();
    let request = Request { llm_request, ..Default::default() };
    let signals = ToolSignals::from_request(&request, Some(WINDOW));
    let (tier, source, confidence) = match pick_tier(&signals, mode, THRESHOLD) {
        PickOutcome::Resolved { tier, source, confidence, .. } => (tier, source, confidence),
        // The original signal-only cascade has no judge after an abstention.
        PickOutcome::ConsultClassifier { default_tier, confidence, .. } =>
            (default_tier, DecisionSource::FallOpen, Some(confidence)),
    };
    Some(json!({
        "tier": match tier { Tier::Capable => "capable", Tier::Efficient => "efficient" },
        "source": source.as_str(), "confidence": confidence, "image_count": image_count,
    }))
}

fn main() -> ExitCode {
    let Some(result) = select() else { return ExitCode::from(2) };
    println!("{result}");
    ExitCode::SUCCESS
}
