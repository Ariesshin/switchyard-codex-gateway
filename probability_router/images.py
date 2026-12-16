"""Explicit local image attachments only: no URL fetch, auth, or prompt logging."""
import base64
import binascii
from .core import ContractError

MAX_IMAGES = 2
MAX_IMAGE_BYTES = 4 * 1024 * 1024


def mime_type(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    raise ContractError('unsupported_image_format')


def read_images(paths):
    if len(paths) > MAX_IMAGES:
        raise ContractError('too_many_images')
    images = []
    for path in paths:
        try:
            with open(path, 'rb') as source:
                data = source.read(MAX_IMAGE_BYTES + 1)
        except (OSError, ValueError):
            raise ContractError('image_unreadable') from None
        if len(data) > MAX_IMAGE_BYTES:
            raise ContractError('image_too_large')
        mime = mime_type(data)
        images.append('data:' + mime + ';base64,' + base64.b64encode(data).decode('ascii'))
    return images


def validate_images(images):
    if not isinstance(images, list) or not 1 <= len(images) <= MAX_IMAGES:
        raise ContractError('invalid_image_count')
    for image in images:
        if not isinstance(image, str) or len(image) > MAX_IMAGE_BYTES * 4 // 3 + 100:
            raise ContractError('invalid_image_payload')
        try:
            header, encoded = image.split(',', 1)
            if header not in ('data:image/png;base64', 'data:image/jpeg;base64', 'data:image/webp;base64'):
                raise ContractError('image_must_be_embedded')
            data = base64.b64decode(encoded, validate=True)
            if len(data) > MAX_IMAGE_BYTES or header != 'data:' + mime_type(data) + ';base64':
                raise ContractError('invalid_image_payload')
        except (ValueError, binascii.Error):
            raise ContractError('invalid_image_payload') from None
    return images
