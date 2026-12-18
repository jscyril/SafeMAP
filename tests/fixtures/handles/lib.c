#include <stdlib.h>

/* Handle fixture for the sequence harness: a tagged-union value and a bag
   that owns up to two values. tag 0 = int, 1 = double. */
struct val {
    int tag;
    union {
        int i;
        double d;
    } u;
    struct val *parent;
};

struct bag {
    int count;
    struct val *items[2];
};

struct val *val_int(int i) {
    struct val *v = malloc(sizeof(struct val));
    if (!v) return NULL;
    v->tag = 0;
    v->u.i = i;
    v->parent = NULL;
    return v;
}

struct val *val_parse(const char *s) {
    if (!s || !((s[0] >= '0' && s[0] <= '9') || s[0] == '-')) return NULL;
    return val_int(atoi(s));
}

struct bag *bag_new(void) {
    struct bag *b = malloc(sizeof(struct bag));
    if (!b) return NULL;
    b->count = 0;
    b->items[0] = NULL;
    b->items[1] = NULL;
    return b;
}

int val_init(struct val *out, int i) {
    if (i < 0) return -1;
    out->tag = 0;
    out->u.i = i;
    out->parent = NULL;
    return 0;
}

int val_tag(const struct val *v) {
    return v->tag;
}

int val_get_int(const struct val *v) {
    if (v->tag != 0) return 0;
    return v->u.i;
}

int val_is_int(const struct val *v) {
    return v && v->tag == 0;
}

int bag_count(const struct bag *b) {
    return b->count;
}

void val_set_double(struct val *v, double d) {
    v->tag = 1;
    v->u.d = d;
}

struct val *bag_at(struct bag *b, int i) {
    if (i < 0 || i >= b->count) return NULL;
    return b->items[i];
}

int bag_add(struct bag *b, struct val *v) {
    if (b->count >= 2) return -1;
    b->items[b->count++] = v;
    return 0;
}

void val_free(struct val *v) {
    free(v);
}

void bag_free(struct bag *b) {
    int i;
    for (i = 0; i < b->count; i++) val_free(b->items[i]);
    free(b);
}
