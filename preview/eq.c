/* Stereo, zero-lookahead parametric EQ for the PipeWire filter-chain LADSPA host. */
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#if defined(__has_include) && __has_include(<ladspa.h>)
#include <ladspa.h>
#else
/* Minimal LADSPA 1.1 ABI declarations so tanchjim_preview.so builds without ladspa-devel installed. */
typedef float LADSPA_Data;
typedef int LADSPA_Properties;
#define LADSPA_PROPERTY_HARD_RT_CAPABLE 0x4
typedef int LADSPA_PortDescriptor;
#define LADSPA_PORT_INPUT   0x1
#define LADSPA_PORT_OUTPUT  0x2
#define LADSPA_PORT_CONTROL 0x4
#define LADSPA_PORT_AUDIO   0x8
typedef int LADSPA_PortRangeHintDescriptor;
#define LADSPA_HINT_BOUNDED_BELOW   0x1
#define LADSPA_HINT_BOUNDED_ABOVE   0x2
#define LADSPA_HINT_LOGARITHMIC     0x10
#define LADSPA_HINT_DEFAULT_MIDDLE  0xC0
#define LADSPA_HINT_DEFAULT_0       0x200
#define LADSPA_HINT_DEFAULT_1       0x240
typedef struct _LADSPA_PortRangeHint {
    LADSPA_PortRangeHintDescriptor HintDescriptor;
    LADSPA_Data LowerBound;
    LADSPA_Data UpperBound;
} LADSPA_PortRangeHint;
typedef void *LADSPA_Handle;
typedef struct _LADSPA_Descriptor {
    unsigned long UniqueID;
    const char *Label;
    LADSPA_Properties Properties;
    const char *Name;
    const char *Maker;
    const char *Copyright;
    unsigned long PortCount;
    const LADSPA_PortDescriptor *PortDescriptors;
    const char *const *PortNames;
    const LADSPA_PortRangeHint *PortRangeHints;
    void *ImplementationData;
    LADSPA_Handle (*instantiate)(const struct _LADSPA_Descriptor *Descriptor,
                                 unsigned long SampleRate);
    void (*connect_port)(LADSPA_Handle Instance,
                         unsigned long Port,
                         LADSPA_Data *DataLocation);
    void (*activate)(LADSPA_Handle Instance);
    void (*run)(LADSPA_Handle Instance, unsigned long SampleCount);
    void (*run_adding)(LADSPA_Handle Instance, unsigned long SampleCount);
    void (*set_run_adding_gain)(LADSPA_Handle Instance, LADSPA_Data Gain);
    void (*deactivate)(LADSPA_Handle Instance);
    void (*cleanup)(LADSPA_Handle Instance);
} LADSPA_Descriptor;
#endif

#define LADSPA_SYMBOL_EXPORT __attribute__((visibility("default")))
#define BANDS 5
#define SETTINGS (1 + BANDS * 4)
#define PORT_COUNT (PREAMP + SETTINGS)
#define PLUGIN_ID 0x544A51UL
#define PLUGIN_LABEL "tanchjim_preview"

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
    float *ports[PORT_COUNT];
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

static LADSPA_Handle instantiate(const LADSPA_Descriptor *descriptor, unsigned long rate)
{
    (void)descriptor;
    if (!rate) return NULL;
    EQ *eq = calloc(1, sizeof(*eq));
    if (eq) {
        eq->rate = (double)rate;
        eq->fade_frames = (unsigned)fmax(1.0, eq->rate * 0.030);
        eq->release = exp(-1.0 / (eq->rate * 0.080));
        eq->limiter = 1.0;
    }
    return eq;
}

static void connect_port(LADSPA_Handle handle, unsigned long index, LADSPA_Data *data)
{
    EQ *eq = handle;
    if (index < PORT_COUNT) eq->ports[index] = data;
}

static void activate(LADSPA_Handle handle)
{
    EQ *eq = handle;
    eq->initialized = false;
    eq->remaining = 0;
    eq->limiter = 1.0;
}

static void run(LADSPA_Handle handle, unsigned long count)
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

    for (unsigned long i = 0; i < count; i++) {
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

#define CTRL_PORT (LADSPA_PORT_INPUT | LADSPA_PORT_CONTROL)
#define BAND_PORT_DESCS CTRL_PORT, CTRL_PORT, CTRL_PORT, CTRL_PORT

static const LADSPA_PortDescriptor port_descriptors[PORT_COUNT] = {
    LADSPA_PORT_INPUT | LADSPA_PORT_AUDIO,
    LADSPA_PORT_INPUT | LADSPA_PORT_AUDIO,
    LADSPA_PORT_OUTPUT | LADSPA_PORT_AUDIO,
    LADSPA_PORT_OUTPUT | LADSPA_PORT_AUDIO,
    CTRL_PORT,
    BAND_PORT_DESCS, BAND_PORT_DESCS, BAND_PORT_DESCS, BAND_PORT_DESCS, BAND_PORT_DESCS,
};

static const char *const port_names[PORT_COUNT] = {
    "in_l", "in_r", "out_l", "out_r", "preamp",
    "type1", "freq1", "gain1", "q1",
    "type2", "freq2", "gain2", "q2",
    "type3", "freq3", "gain3", "q3",
    "type4", "freq4", "gain4", "q4",
    "type5", "freq5", "gain5", "q5",
};

#define BOUNDED (LADSPA_HINT_BOUNDED_BELOW | LADSPA_HINT_BOUNDED_ABOVE)
#define BAND_PORT_HINTS \
    { BOUNDED | LADSPA_HINT_DEFAULT_0, 0.0f, 3.0f }, \
    { BOUNDED | LADSPA_HINT_LOGARITHMIC | LADSPA_HINT_DEFAULT_MIDDLE, 20.0f, 20000.0f }, \
    { BOUNDED | LADSPA_HINT_DEFAULT_0, -12.0f, 12.0f }, \
    { BOUNDED | LADSPA_HINT_DEFAULT_1, 0.1f, 10.0f }

static const LADSPA_PortRangeHint port_hints[PORT_COUNT] = {
    { 0, 0.0f, 0.0f },
    { 0, 0.0f, 0.0f },
    { 0, 0.0f, 0.0f },
    { 0, 0.0f, 0.0f },
    { BOUNDED | LADSPA_HINT_DEFAULT_0, -120.0f, 0.0f },
    BAND_PORT_HINTS, BAND_PORT_HINTS, BAND_PORT_HINTS, BAND_PORT_HINTS, BAND_PORT_HINTS,
};

static const LADSPA_Descriptor descriptor = {
    .UniqueID = PLUGIN_ID,
    .Label = PLUGIN_LABEL,
    .Properties = LADSPA_PROPERTY_HARD_RT_CAPABLE,
    .Name = "Halo EQ Live Preview",
    .Maker = "Halo EQ",
    .Copyright = "MIT",
    .PortCount = PORT_COUNT,
    .PortDescriptors = port_descriptors,
    .PortNames = port_names,
    .PortRangeHints = port_hints,
    .instantiate = instantiate,
    .connect_port = connect_port,
    .activate = activate,
    .run = run,
    .cleanup = free,
};

LADSPA_SYMBOL_EXPORT const LADSPA_Descriptor *ladspa_descriptor(unsigned long index)
{
    return index == 0 ? &descriptor : NULL;
}
