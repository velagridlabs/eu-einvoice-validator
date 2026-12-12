/* Bound the Java heap of the Saxon (GraalVM native image) isolate that saxonche creates.
 *
 * saxonche calls graal_create_isolate(NULL, ...): no options, so the heap may grow to 80 % of the container limit
 * before Saxon collects garbage, and its Python API cannot change that. This library is loaded with RTLD_GLOBAL before
 * saxonche (app/saxon_heap.py), so that call resolves to the function below. It forwards to the real one with
 *   - `-Xmx` / `-Xmn`: the maximum heap and a small young generation, so garbage is collected in time (an argument
 *     vector, isolate parameters version 3);
 *   - `reserved_address_space_size`: twice that, the hard ceiling including the collector's copy space (version 1).
 * The image build runs this and fails if the cap is not accepted, so a Saxon upgrade cannot silently drop it.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

/* __graal_create_isolate_params_t up to version 3 (graal_isolate.h). The four last fields are named _reserved_1..4
 * there; they are what GraalVM's own launcher fills in (JavaMainWrapper / IsolateArgumentParser). */
struct isolate_params {
    int version;
    size_t reserved_address_space_size;
    const char *auxiliary_image_path;
    size_t auxiliary_image_reserved_space_size;
    int argc;
    char **argv;
    int ignore_unrecognized_arguments;
    int exit_when_argument_parsing_fails;
    char zero_padding[128];
};

typedef int (*create_fn)(void *, void **, void **);

static char core_path[4096];
static char xmx[32], xmn[32];
static size_t heap_bytes;
static int applied;

int saxon_heap_configure(const char *path, size_t megabytes) {
    if (strlen(path) >= sizeof core_path || megabytes == 0) return -1;
    strcpy(core_path, path);
    snprintf(xmx, sizeof xmx, "-Xmx%zum", megabytes);
    snprintf(xmn, sizeof xmn, "-Xmn%zum", megabytes / 5);
    heap_bytes = megabytes * 1024 * 1024;
    return 0;
}

int saxon_heap_applied(void) { return applied; }

int graal_create_isolate(void *params, void **isolate, void **thread) {
    static char *argv[] = {"saxon", xmx, xmn, NULL};
    void *core = dlopen(core_path, RTLD_LAZY | RTLD_NOLOAD);
    create_fn real = core ? (create_fn)dlsym(core, "graal_create_isolate") : NULL;
    if (!real || real == (create_fn)graal_create_isolate) return 1;
    if (params || !heap_bytes) return real(params, isolate, thread);
    struct isolate_params capped;
    memset(&capped, 0, sizeof capped);
    capped.version = 3;
    capped.reserved_address_space_size = 2 * heap_bytes;
    capped.argc = 3;
    capped.argv = argv;
    capped.exit_when_argument_parsing_fails = 1;
    int rc = real(&capped, isolate, thread);
    applied = rc == 0;
    return rc;
}
