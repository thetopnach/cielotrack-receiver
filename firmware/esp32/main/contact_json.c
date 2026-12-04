#include "contact_json.h"
#include "receiver_ext.h"

#include <math.h>
#include <stdio.h>
#include <string.h>

int contact_append_number(char *out, size_t size, int used, const char *key, double value) {
    if (isnan(value)) return used;
    return used + snprintf(out + used, size > (size_t)used ? size - used : 0,
                           ",\"%s\":%.7f", key, value);
}

int contact_append_string(char *out, size_t size, int used, const char *key,
                          const char *value) {
    if (value == NULL || value[0] == '\0') return used;
    return used + snprintf(out + used, size > (size_t)used ? size - used : 0,
                           ",\"%s\":\"%s\"", key, value);
}

int contact_append_fields(char *out, size_t size, int used, const uplink_contact_t *c) {
    used = contact_append_string(out, size, used, "mac", c->mac);
    used = contact_append_string(out, size, used, "uas_id", c->uas_id);
    used = contact_append_string(out, size, used, "ua_type", c->ua_type);
    used = contact_append_number(out, size, used, "lat", c->lat);
    used = contact_append_number(out, size, used, "lon", c->lon);
    used = contact_append_number(out, size, used, "altitude_m", c->altitude_m);
    /* Right after altitude_m so the pair is never split: the number is meaningless to
     * the server without knowing what it is measured against. */
    used = contact_append_string(out, size, used, "altitude_ref", c->altitude_ref);
    used = contact_append_number(out, size, used, "height_m", c->height_m);
    used = contact_append_string(out, size, used, "height_ref", c->height_ref);
    used = contact_append_number(out, size, used, "speed_mps", c->speed_mps);
    /* Extension seam: an out-of-tree overlay may append its own fields here (a fleet tag,
     * a partner measurement). No-op in the open build. */
    used = receiver_ext_append_contact_fields(out, size, used, c);
    return used;
}

int contact_append_positions(char *out, size_t size, int used, const char *observed_at,
                             const char *message_type, const uplink_contact_t *c) {
    /* No coordinate, no path point. The server drops a positionless point anyway, and the
     * detection still carries the contact; sending an empty "positions":[] would only claim
     * a route it cannot draw. */
    if (isnan(c->lat) || isnan(c->lon) || observed_at == NULL || observed_at[0] == '\0') {
        return used;
    }
    /* observed_at opens the object, so it is written directly rather than through
     * contact_append_string (which prefixes a comma for a field that follows one). */
    used += snprintf(out + used, size > (size_t)used ? size - used : 0,
                     ",\"positions\":[{\"observed_at\":\"%s\"", observed_at);
    used = contact_append_number(out, size, used, "lat", c->lat);
    used = contact_append_number(out, size, used, "lon", c->lon);
    used = contact_append_number(out, size, used, "altitude_m", c->altitude_m);
    used = contact_append_number(out, size, used, "height_m", c->height_m);
    used = contact_append_string(out, size, used, "height_ref", c->height_ref);
    used = contact_append_number(out, size, used, "speed_mps", c->speed_mps);
    used = contact_append_number(out, size, used, "vertical_speed_mps", c->vertical_speed_mps);
    used = contact_append_number(out, size, used, "heading_deg", c->heading_deg);
    /* An integer, like the detection's own rssi_dbm — a frame that was received has a
     * signal strength, so there is no absent case to omit. */
    used += snprintf(out + used, size > (size_t)used ? size - used : 0,
                     ",\"rssi_dbm\":%d", c->rssi_dbm);
    used = contact_append_string(out, size, used, "message_type", message_type);
    used += snprintf(out + used, size > (size_t)used ? size - used : 0, "}]");
    return used;
}
