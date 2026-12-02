/**
 * ChirpStack v4 Codec — Dragino LT-22222-L (MOD1 status uplink, FPort 2)
 *
 * Payload (11 bytes, big-endian):
 *   AVI1(2) AVI2(2) ACI1(2) ACI2(2) DIDORO(1) reserve(1) MOD(1)
 *   DIDORO bits: 7=RO1 6=RO2 4=DI2 3=DI1 1=DO2 0=DO1
 *
 * decoded object fields (targets for the ChirpStack MQTT input's JMESPath)
 *   object.avi1_V, object.avi2_V   : voltage inputs (V)
 *   object.aci1_mA, object.aci2_mA : current inputs (mA)
 *   object.ro1, object.ro2         : relay state (1 = closed)
 *   object.di1, object.di2         : raw DI bits as the device reports them
 *   object.do1, object.do2         : raw DO bits
 *   object.mode                    : working mode (1 = MOD1)
 *   object.tank_low, object.tank_high : 1 = that level contact is active
 *   object.tank_level              : 0 = low, 1 = middle, 2 = high
 *   object.tank_fault              : 1 = high active without low (wiring/sensor)
 *
 * Source: Dragino LT-22222-L user manual (read 2026-11-29). The DI polarity is
 * ambiguous there and must be confirmed on the bench — set the three constants
 * below to match the site, nothing else needs editing.
 *
 * Copyright (c) 2026, AoT Project Authors. All rights reserved.
 */

// ----- site settings -----
// Raw DI bit value that means "the level contact is active".
var DI_ACTIVE = 1;
// Which DI carries the low-level contact and which the high-level one.
var DI_LOW = 1;
var DI_HIGH = 2;

function u16(bytes, i) {
  return (bytes[i] << 8) | bytes[i + 1];
}

function decodeUplink(input) {
  var b = input.bytes;
  if (input.fPort !== 2 || b.length !== 11) {
    return { data: {} };
  }
  var mode = b[10] & 0x3f;
  if (mode !== 1) {
    return { data: { mode: mode } };
  }

  var io = b[8];
  var di = { 1: (io >> 3) & 1, 2: (io >> 4) & 1 };
  var low = di[DI_LOW] === DI_ACTIVE ? 1 : 0;
  var high = di[DI_HIGH] === DI_ACTIVE ? 1 : 0;

  return {
    data: {
      avi1_V: u16(b, 0) / 1000,
      avi2_V: u16(b, 2) / 1000,
      aci1_mA: u16(b, 4) / 1000,
      aci2_mA: u16(b, 6) / 1000,
      ro1: (io >> 7) & 1,
      ro2: (io >> 6) & 1,
      di1: di[1],
      di2: di[2],
      do1: io & 1,
      do2: (io >> 1) & 1,
      mode: mode,
      tank_low: low,
      tank_high: high,
      tank_level: high ? 2 : (low ? 1 : 0),
      tank_fault: high && !low ? 1 : 0
    }
  };
}
