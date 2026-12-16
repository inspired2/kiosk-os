/* Private browser preload: refuse an unguarded native file chooser before
 * Chromium main runs. GTK itself is patched; no GTK calls are interposed.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>

#include <gtk/gtk.h>

#ifndef KIOSK_GTK_LIBRARY
#error KIOSK_GTK_LIBRARY must name the guarded GTK3 shared library
#endif

static void fail(const char *reason)
{
    fprintf(stderr, "kiosk: refusing unguarded native file picker: %s\n", reason);
    _exit(126);
}

static int expected_library(void *symbol)
{
    Dl_info info;
    struct stat expected, actual;

    return symbol != NULL && dladdr(symbol, &info) != 0 &&
           info.dli_fname != NULL && stat(KIOSK_GTK_LIBRARY, &expected) == 0 &&
           stat(info.dli_fname, &actual) == 0 &&
           actual.st_dev == expected.st_dev && actual.st_ino == expected.st_ino;
}

void kiosk_gtk_guard_check(void)
{
    /* A real reference keeps GTK3 in DT_NEEDED. It is loaded before this
     * constructor, so Chromium's RTLD_NOLOAD check selects GTK3, even when
     * GTK4 is also installed. Never initialize GTK or open a display here.
     */
    if (dlopen("libgtk-4.so.1", RTLD_NOW | RTLD_NOLOAD) != NULL)
        fail("GTK4 was already loaded");

    if (gtk_get_major_version() != 3)
        fail("GTK3 did not load");

    void *gtk = dlopen("libgtk-3.so.0", RTLD_NOW | RTLD_NOLOAD);
    if (gtk == NULL)
        fail("GTK3 is unavailable");

    void *marker = dlsym(gtk, "gtk_kiosk_file_chooser_guard_abi");
    void *chooser = dlsym(gtk, "gtk_file_chooser_dialog_get_type");
    if (!expected_library(marker) || !expected_library(chooser))
        fail("GTK3 is not the kiosk guard build");
    if (chooser != dlsym(RTLD_DEFAULT, "gtk_file_chooser_dialog_get_type"))
        fail("a second GTK3 overrides the chooser");

    guint (*guard_abi)(void) = (guint (*)(void))marker;
    if (guard_abi() != 1)
        fail("unsupported native chooser guard ABI");

    dlclose(gtk);
}

__attribute__((constructor)) static void kiosk_gtk_guard_start(void)
{
    kiosk_gtk_guard_check();
}
