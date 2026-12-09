#pragma once
// Shared by the scanner nodes (src/node.cpp) and the central (src/central.cpp).

#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <mbedtls/md.h>

#if !__has_include("link_key.h")
#error "Missing include/link_key.h: copy include/link_key.example.h to include/link_key.h and set the team key (Step 3.1)"
#endif
#include "link_key.h"

// All boards must use the same channel. Nothing joins a Wi-Fi network, so any
// 2.4 GHz channel works; pick a quiet one if channel 1 is crowded.
#define ESPNOW_CHANNEL 1

static const uint8_t BROADCAST_ADDR[6] = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};

// Every packet, both directions:  JSON payload | boot (4) | counter (4) | tag (16)
// tag = first 16 bytes of HMAC-SHA256(LINK_KEY, sender MAC | payload | boot | counter).
// boot and counter are the central's: its power-up number (kept in flash, it only goes
// up) and its beacon number. Nodes echo the latest beacon's pair, so the central can
// reject old packets. The sender MAC is signed too, so a packet re-sent from another
// address fails the check (no redirecting nodes to a relay).
static const size_t LINK_TAG = 16;
static const size_t LINK_OVERHEAD = 8 + LINK_TAG;

static_assert(sizeof(LINK_KEY) == 32, "LINK_KEY must be 32 bytes");

static uint8_t linkSelf[6];  // this board's ESP-NOW (station) MAC, set by espnowBegin()

inline void linkHmac(const uint8_t* src, const uint8_t* data, size_t len, uint8_t out[32]) {
  mbedtls_md_context_t ctx;
  mbedtls_md_init(&ctx);
  mbedtls_md_setup(&ctx, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 1);
  mbedtls_md_hmac_starts(&ctx, LINK_KEY, sizeof(LINK_KEY));
  mbedtls_md_hmac_update(&ctx, src, 6);
  mbedtls_md_hmac_update(&ctx, data, len);
  mbedtls_md_hmac_finish(&ctx, out);
  mbedtls_md_free(&ctx);
}

// buf holds `len` payload bytes and has LINK_OVERHEAD bytes free after them. Returns the packet length.
inline size_t linkSign(uint8_t* buf, size_t len, uint32_t boot, uint32_t counter) {
  memcpy(buf + len, &boot, 4);
  memcpy(buf + len + 4, &counter, 4);
  len += 8;
  uint8_t mac[32];
  linkHmac(linkSelf, buf, len, mac);
  memcpy(buf + len, mac, LINK_TAG);
  return len + LINK_TAG;
}

// True if `src` signed it with our key; then gives the payload length, boot and counter.
inline bool linkVerify(const uint8_t* src, const uint8_t* data, size_t len, size_t* payloadLen, uint32_t* boot,
                       uint32_t* counter) {
  if (len <= LINK_OVERHEAD) return false;
  size_t signedLen = len - LINK_TAG;
  uint8_t mac[32];
  linkHmac(src, data, signedLen, mac);
  uint8_t diff = 0;  // constant-time compare
  for (size_t i = 0; i < LINK_TAG; i++) diff |= mac[i] ^ data[signedLen + i];
  if (diff) return false;
  memcpy(boot, data + signedLen - 8, 4);
  memcpy(counter, data + signedLen - 4, 4);
  *payloadLen = signedLen - 8;
  return true;
}

// Refuses to run with the all-zero key from link_key.example.h.
inline void linkCheckKey() {
  uint8_t any = 0;
  for (uint8_t b : LINK_KEY) any |= b;
  while (!any) {
    Serial.println("LINK_KEY is still the example key: set your team key in include/link_key.h and reflash");
    delay(5000);
  }
}

// Wi-Fi radio on, no network joined, fixed channel, then ESP-NOW.
inline void espnowBegin(esp_now_recv_cb_t onRecv) {
  linkCheckKey();
  WiFi.mode(WIFI_STA);
  WiFi.setChannel(ESPNOW_CHANNEL);
  while (!WiFi.STA.started()) delay(50);
  esp_wifi_get_mac(WIFI_IF_STA, linkSelf);
  if (esp_now_init() != ESP_OK) {
    Serial.println("ESP-NOW init failed, restarting");
    delay(1000);
    ESP.restart();
  }
  esp_now_register_recv_cb(onRecv);
}

inline void espnowAddPeer(const uint8_t* mac) {
  if (esp_now_is_peer_exist(mac)) return;
  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, mac, 6);
  peer.channel = ESPNOW_CHANNEL;
  peer.ifidx = WIFI_IF_STA;
  esp_now_add_peer(&peer);
}
