/* Stereo, zero-lookahead parametric EQ for the PipeWire filter-chain LV2 host. */
#include <lv2/core/lv2.h>
#include <math.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#define BANDS 5
#define SETTINGS (1 + BANDS * 4)
#define PLUGIN_URI "urn:tanchjim-eq:live-preview"

enum { FL, FR, OUT_FL, OUT_FR, PREAMP };
enum { PEAKING, LOW_SHELF, HIGH_SHELF, LOW_PASS };

typedef struct {
    double b0, b1, b2, a1, a2;
    double z1[2], z2[2];
} Biquad;

typedef struct {
    Biquad bands[BANDS];
    double level;
} Chain;

typedef struct {
    float *ports[PREAMP + SETTINGS];
    float settings[SETTINGS];
    Chain chain[2];
    double rate, limiter, release;
    unsigned fade_frames, remaining, active;
    bool initialized;
} EQ;

static Biquad biquad(int type, double f, double gain, double q, double rate)
{
    const double w = 2.0 * acos(-1.0) * fmin(f, 0.49 * rate) / rate;
    const double c = cos(w), alpha = sin(w) / (2.0 * q);
    const double A = pow(10.0, gain / 40.0), s = 2.0 * sqrt(A) * alpha;
    double b0, b1, b2, a0, a1, a2;

    switch (type) {
    case LOW_PASS:
        b0 = b2 = (1.0 - c) / 2.0;
        b1 = 1.0 - c;
        a0 = 1.0 + alpha;
        a1 = -2.0 * c;
        a2 = 1.0 - alpha;
        break;
    case LOW_SHELF:
        b0 = A * ((A + 1) - (A - 1) * c + s);
        b1 = 2 * A * ((A - 1) - (A + 1) * c);
        b2 = A * ((A + 1) - (A - 1) * c - s);
        a0 = (A + 1) + (A - 1) * c + s;
        a1 = -2 * ((A - 1) + (A + 1) * c);
        a2 = (A + 1) + (A - 1) * c - s;
        break;
    case HIGH_SHELF:
        b0 = A * ((A + 1) + (A - 1) * c + s);
        b1 = -2 * A * ((A - 1) + (A + 1) * c);
        b2 = A * ((A + 1) + (A - 1) * c - s);
        a0 = (A + 1) - (A - 1) * c + s;
        a1 = 2 * ((A - 1) - (A + 1) * c);
        a2 = (A + 1) - (A - 1) * c - s;
        break;
    default:
        b0 = 1.0 + alpha * A;
        b1 = a1 = -2.0 * c;
        b2 = 1.0 - alpha * A;
        a0 = 1.0 + alpha / A;
        a2 = 1.0 - alpha / A;
    }
    return (Biquad){ .b0 = b0/a0, .b1 = b1/a0, .b2 = b2/a0,
                     .a1 = a1/a0, .a2 = a2/a0 };
}

static double bounded(double v, double lo, double hi)
{
    return isfinite(v) ? fmax(lo, fmin(hi, v)) : lo;
}

static void configure(Chain *chain, const float *settings, double rate)
{
    chain->level = pow(10.0, bounded(settings[0], -120, 0) / 20.0);
    for (unsigned i = 0; i < BANDS; i++) {
        const float *band = settings + 1 + i * 4;
        int type = (int)bounded(band[0], PEAKING, i == BANDS - 1 ? LOW_PASS : HIGH_SHELF);
        double gain = bounded(band[2], -12, 12);
        chain->bands[i] = type != LOW_PASS && gain == 0 ? (Biquad){ .b0 = 1 } :
            biquad(type, bounded(band[1], 20, 20000), gain, bounded(band[3], 0.1, 10), rate);
    }
}

static double process(Chain *chain, unsigned channel, double x)
{
    x *= chain->level;
    for (unsigned i = 0; i < BANDS; i++) {
        Biquad *b = &chain->bands[i];
        const double y = b->b0 * x + b->z1[channel];
        b->z1[channel] = b->b1 * x - b->a1 * y + b->z2[channel];
        b->z2[channel] = b->b2 * x - b->a2 * y;
        /* Avoid denormal filter tails during silence. */
        if (fabs(b->z1[channel]) < 1e-24) b->z1[channel] = 0;
        if (fabs(b->z2[channel]) < 1e-24) b->z2[channel] = 0;
        x = y;
    }
    return x;
}

static LV2_Handle instantiate(const LV2_Descriptor *descriptor, double rate,
                              const char *bundle, const LV2_Feature *const *features)
{
    (void)descriptor;
    (void)bundle;
    (void)features;
    EQ *eq = calloc(1, sizeof(*eq));
    if (eq) {
        eq->rate = rate;
        eq->fade_frames = (unsigned)fmax(1, rate * 0.030);
        eq->release = exp(-1.0 / (rate * 0.080));
        eq->limiter = 1.0;
    }
    return eq;
}

static void connect_port(LV2_Handle handle, uint32_t index, void *data)
{
    EQ *eq = handle;
    if (index < PREAMP + SETTINGS) eq->ports[index] = data;
}

static void activate(LV2_Handle handle)
{
    EQ *eq = handle;
    eq->initialized = false;
    eq->remaining = 0;
    eq->limiter = 1.0;
}

static void run(LV2_Handle handle, uint32_t count)
{
    EQ *eq = handle;
    /* Keep only the latest request while a crossfade is finishing. */
    if (!eq->remaining) {
        float settings[SETTINGS];
        for (unsigned i = 0; i < SETTINGS; i++) settings[i] = *eq->ports[PREAMP + i];
        if (!eq->initialized) {
            configure(&eq->chain[eq->active], settings, eq->rate);
            eq->initialized = true;
            memcpy(eq->settings, settings, sizeof(settings));
        } else if (memcmp(eq->settings, settings, sizeof(settings))) {
            configure(&eq->chain[1 - eq->active], settings, eq->rate);
            memcpy(eq->settings, settings, sizeof(settings));
            eq->remaining = eq->fade_frames;
        }
    }

    for (uint32_t i = 0; i < count; i++) {
        double out[2];
        for (unsigned ch = 0; ch < 2; ch++) {
            const double sample = eq->ports[FL + ch][i];
            const double input = isfinite(sample) ? bounded(sample, -16, 16) : 0;
            out[ch] = process(&eq->chain[eq->active], ch, input);
            if (eq->remaining) {
                const double next = process(&eq->chain[1 - eq->active], ch, input);
                const double mix = 1.0 - (double)eq->remaining / eq->fade_frames;
                out[ch] += mix * (next - out[ch]);
            }
        }
        if (eq->remaining && --eq->remaining == 0) eq->active = 1 - eq->active;
        const double peak = fmax(fabs(out[0]), fabs(out[1]));
        const double target = peak > 0.98 ? 0.98 / peak : 1.0;
        eq->limiter = fmin(target, 1.0 - (1.0 - eq->limiter) * eq->release);
        for (unsigned ch = 0; ch < 2; ch++)
            eq->ports[OUT_FL + ch][i] = (float)(out[ch] * eq->limiter);
    }
}

static const LV2_Descriptor descriptor = {
    .URI = PLUGIN_URI, .instantiate = instantiate, .connect_port = connect_port,
    .activate = activate, .run = run, .cleanup = free
};

LV2_SYMBOL_EXPORT const LV2_Descriptor *lv2_descriptor(uint32_t index)
{
    return index == 0 ? &descriptor : NULL;
}
