#pragma once
// Shared by the scanner nodes (src/node.cpp) and the central (src/central.cpp).

#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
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
// tag = first 16 bytes of HMAC-SHA256(LINK_KEY, payload | boot | counter).
// boot and counter are the central's: its random id for this power-up and its beacon
// number. Nodes echo the latest beacon's pair, so the central can reject old packets.
static const size_t LINK_TAG = 16;
static const size_t LINK_OVERHEAD = 8 + LINK_TAG;

static_assert(sizeof(LINK_KEY) == 32, "LINK_KEY must be 32 bytes");

inline void linkHmac(const uint8_t* data, size_t len, uint8_t out[32]) {
  mbedtls_md_hmac(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), LINK_KEY, sizeof(LINK_KEY), data, len, out);
}

// buf holds `len` payload bytes and has LINK_OVERHEAD bytes free after them. Returns the packet length.
inline size_t linkSign(uint8_t* buf, size_t len, uint32_t boot, uint32_t counter) {
  memcpy(buf + len, &boot, 4);
  memcpy(buf + len + 4, &counter, 4);
  len += 8;
  uint8_t mac[32];
  linkHmac(buf, len, mac);
  memcpy(buf + len, mac, LINK_TAG);
  return len + LINK_TAG;
}

// True if the tag is right; then gives the payload length, boot and counter.
inline bool linkVerify(const uint8_t* data, size_t len, size_t* payloadLen, uint32_t* boot, uint32_t* counter) {
  if (len <= LINK_OVERHEAD) return false;
  size_t signedLen = len - LINK_TAG;
  uint8_t mac[32];
  linkHmac(data, signedLen, mac);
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
