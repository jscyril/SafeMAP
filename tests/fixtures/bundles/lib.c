#include <stdlib.h>

struct node {
    int value;
    struct node *parent;
    struct node *child;
};

int is_odd(int n);

int is_even(int n) {
    if (n <= 0) return 1;
    return is_odd(n - 1);
}

int is_odd(int n) {
    if (n <= 0) return 0;
    return is_even(n - 1);
}

struct node *node_new(int v) {
    struct node *n = malloc(sizeof(struct node));
    if (n == NULL) return NULL;
    n->value = v;
    n->parent = NULL;
    n->child = NULL;
    return n;
}

static struct node *node_make(struct node *parent, int v) {
    struct node *n = malloc(sizeof(struct node));
    if (n == NULL) return NULL;
    n->value = v;
    n->parent = parent;
    n->child = NULL;
    return n;
}

/* Like parson's json_value_init_array: the helper gets the fresh value. */
struct node *node_pair(int v) {
    struct node *n = malloc(sizeof(struct node));
    if (n == NULL) return NULL;
    n->value = v;
    n->parent = NULL;
    n->child = node_make(n, v + 1);
    return n;
}

int node_add_child(struct node *n, int v) {
    struct node *c;
    if (n->child != NULL) return -1;
    c = node_make(NULL, v);
    if (c == NULL) return -1;
    n->child = c;
    return 0;
}

int node_value(const struct node *n) {
    return n->value;
}

int node_depth(const struct node *n) {
    int depth = 0;
    while (n->child != NULL) {
        n = n->child;
        depth++;
    }
    return depth;
}

static void node_free_children(struct node *n);

void node_free(struct node *n) {
    if (n == NULL) return;
    node_free_children(n);
    free(n);
}

static void node_free_children(struct node *n) {
    node_free(n->child);
    n->child = NULL;
}

static int counter;

static int bump(void) {
    counter = counter + 1;
    return counter;
}

int next_id(void) {
    return bump();
}
