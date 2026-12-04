/* The one field list every contact is serialised through.
 *
 * This is the regression that shipped: the decoder read a drone's height above takeoff
 * correctly, but the writer that put a contact on the wire carried only altitude_m and
 * neither the reference nor the broadcast height. The server, given a bare number with
 * no reference, read it as absolute WGS84, subtracted the terrain, and every low pass
 * over ~200 m of Texas rendered at zero feet. So the thing worth proving on the host is
 * not that a number serialises — it is that altitude_m never travels without saying what
 * it is measured against, and that "absolute" reaches the server as the word it branches
 * on rather than the "abs" the console log uses.
 */
#include "../esp32/main/contact_json.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

static int passed, failed;

static void check(const char *name, bool ok, const char *detail) {
    printf("  %s  %s", ok ? "PASS" : "FAIL", name);
    if (!ok && detail) printf("  - %s", detail);
    printf("\n");
    if (ok) passed++; else failed++;
}

static const char *build(const uplink_contact_t *c, char *out, size_t size) {
    int used = snprintf(out, size, "{\"detected_at\":\"t\"");
    used = contact_append_fields(out, size, used, c);
    snprintf(out + used, size > (size_t)used ? size - used : 0, "}");
    return out;
}

int main(void) {
    printf("contact json fields\n");
    char json[512];

    /* A height-above-takeoff catch — the MK30 case. altitude_m holds the AGL value and
     * the reference must ride with it, and the broadcast height is its own field. */
    uplink_contact_t agl = { .lat = 32.99, .lon = -96.67, .altitude_m = 106.5,
                             .height_m = 106.5, .speed_mps = 12.0 };
    snprintf(agl.altitude_ref, sizeof agl.altitude_ref, "agl");
    snprintf(agl.height_ref, sizeof agl.height_ref, "takeoff");
    build(&agl, json, sizeof json);
    check("agl contact carries altitude_ref \"agl\"",
          strstr(json, "\"altitude_ref\":\"agl\"") != NULL, json);
    check("agl contact carries altitude_m", strstr(json, "\"altitude_m\":106.5") != NULL, json);
    check("agl contact carries the broadcast height",
          strstr(json, "\"height_m\":106.5") != NULL, json);
    check("agl contact carries height_ref \"takeoff\"",
          strstr(json, "\"height_ref\":\"takeoff\"") != NULL, json);

    /* An absolute-altitude catch. The reference must be the server's exact word. */
    uplink_contact_t abs_alt = { .lat = 32.99, .lon = -96.67, .altitude_m = 250.0,
                                 .height_m = NAN, .speed_mps = 5.0 };
    snprintf(abs_alt.altitude_ref, sizeof abs_alt.altitude_ref, "absolute");
    build(&abs_alt, json, sizeof json);
    check("absolute contact carries altitude_ref \"absolute\"",
          strstr(json, "\"altitude_ref\":\"absolute\"") != NULL, json);
    check("absolute is spelled in full, never \"abs\"",
          strstr(json, "\"abs\"") == NULL, json);
    check("a contact with no broadcast height omits height_m entirely",
          strstr(json, "height_m") == NULL, json);
    check("a contact with no broadcast height omits height_ref entirely",
          strstr(json, "height_ref") == NULL, json);

    /* A Basic ID frame — identity, no position, no altitude. Absent fields are omitted,
     * not sent as nulls: "we do not know" is a different claim from "it is nothing". */
    uplink_contact_t bare = { .lat = NAN, .lon = NAN, .altitude_m = NAN, .height_m = NAN,
                              .speed_mps = NAN };
    snprintf(bare.uas_id, sizeof bare.uas_id, "1786501045");
    build(&bare, json, sizeof json);
    check("a positionless contact omits altitude_m", strstr(json, "altitude_m") == NULL, json);
    check("a positionless contact omits altitude_ref", strstr(json, "altitude_ref") == NULL, json);
    check("a positionless contact still carries its uas_id",
          strstr(json, "\"uas_id\":\"1786501045\"") != NULL, json);
    check("no field is ever emitted as null", strstr(json, ":null") == NULL, json);

    /* --- positions: the per-frame fix the receiver attaches so our flights carry a path
     * like the feed's, in the server's track-point shape. One point per detection; the
     * server stitches consecutive frames of one aircraft into a flight. --- */
    printf("\npositions\n");

    /* A positioned Location frame — the MK30 case again. The point carries this frame's
     * fix, stamped with the detection's own time, with the reference riding along. */
    uplink_contact_t pos = { .lat = 32.9953, .lon = -96.6769, .altitude_m = 210.0,
                             .height_m = 90.0, .speed_mps = 12.0,
                             .vertical_speed_mps = -1.5, .heading_deg = 270.0,
                             .rssi_dbm = -78 };
    snprintf(pos.altitude_ref, sizeof pos.altitude_ref, "absolute");
    snprintf(pos.height_ref, sizeof pos.height_ref, "takeoff");
    int used = snprintf(json, sizeof json, "{\"detected_at\":\"2026-12-04T00:00:00.100Z\"");
    used = contact_append_fields(json, sizeof json, used, &pos);
    used = contact_append_positions(json, sizeof json, used,
                                    "2026-12-04T00:00:00.100Z", "BLE", &pos);
    snprintf(json + used, sizeof json > (size_t)used ? sizeof json - used : 0, "}");
    check("a positioned contact carries a positions array",
          strstr(json, "\"positions\":[{") != NULL, json);
    check("the point is stamped with the detection's time",
          strstr(json, "\"observed_at\":\"2026-12-04T00:00:00.100Z\"") != NULL, json);
    check("the point carries its coordinate",
          strstr(json, "\"lat\":32.9953000") != NULL
          && strstr(json, "\"lon\":-96.6769000") != NULL, json);
    check("the point carries altitude and the broadcast height",
          strstr(json, "\"altitude_m\":210.0000000") != NULL
          && strstr(json, "\"height_m\":90.0000000") != NULL, json);
    check("the height reference rides into the point",
          strstr(json, "\"positions\":[{") != NULL
          && strstr(strstr(json, "\"positions\""), "\"height_ref\":\"takeoff\"") != NULL, json);
    check("the point carries climb rate and heading for the chevrons",
          strstr(json, "\"vertical_speed_mps\":-1.5000000") != NULL
          && strstr(json, "\"heading_deg\":270.0000000") != NULL, json);
    check("the point carries rssi as an integer and its transport",
          strstr(json, "\"rssi_dbm\":-78") != NULL
          && strstr(json, "\"message_type\":\"BLE\"") != NULL, json);
    check("still no field emitted as null", strstr(json, ":null") == NULL, json);

    /* A fix with no climb/heading decoded omits them rather than sending a zero that
     * would read as "straight and level, due north". */
    uplink_contact_t spare = { .lat = 32.99, .lon = -96.67, .altitude_m = NAN,
                               .height_m = NAN, .speed_mps = NAN,
                               .vertical_speed_mps = NAN, .heading_deg = NAN,
                               .rssi_dbm = -90 };
    used = contact_append_positions(json, sizeof json,
                                    snprintf(json, sizeof json, "x"),
                                    "t", "Wi-Fi", &spare);
    json[used] = '\0';
    check("an undecoded climb rate is omitted, not sent as zero",
          strstr(json, "vertical_speed_mps") == NULL, json);
    check("an undecoded heading is omitted, not sent as zero",
          strstr(json, "heading_deg") == NULL, json);

    /* A Basic ID frame has no coordinate, so it contributes no point — the detection is
     * still uploaded, it just adds nothing to the route. */
    uplink_contact_t nofix = { .lat = NAN, .lon = NAN, .altitude_m = NAN, .height_m = NAN,
                               .speed_mps = NAN, .vertical_speed_mps = NAN,
                               .heading_deg = NAN, .rssi_dbm = -80 };
    used = contact_append_positions(json, sizeof json,
                                    snprintf(json, sizeof json, "x"), "t", "BLE", &nofix);
    json[used] = '\0';
    check("a positionless contact attaches no positions array",
          strstr(json, "positions") == NULL, json);

    /* No coordinate means no point even if a time was somehow passed, and an empty stamp
     * means no point even with a coordinate — a point needs both to be plotted and keyed. */
    used = contact_append_positions(json, sizeof json,
                                    snprintf(json, sizeof json, "x"), "", "BLE", &pos);
    json[used] = '\0';
    check("a point with no stamp is not emitted", strstr(json, "positions") == NULL, json);

    printf("\n%d/%d passed\n", passed, passed + failed);
    return failed ? 1 : 0;
}
