#pragma once
// Copy this file to include/link_key.h and put your team key there.
// link_key.h is ignored by Git, so the key is never uploaded.
//
// The key signs every ESP-NOW packet (HMAC-SHA256). The central and every node
// must have the SAME key; boards with another key are ignored.
//
// Make a new random key (prints the 32 bytes ready to paste):
//   python -c "import secrets; print(', '.join(f'0x{b:02x}' for b in secrets.token_bytes(32)))"
//
// The firmware refuses to start while the key is all zeros.

static const uint8_t LINK_KEY[32] = {
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
    0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
};
