/* With no arguments, inspect the compiled type methods without opening a
 * display. --lifecycle additionally checks real dialog cancellation and
 * destruction under Xvfb. Plain GtkDialog, used by the restricted portal UI,
 * must retain its ordinary show/map behavior in both checks.
 */
#include <gtk/gtk.h>

static void check_types(void)
{
    GtkWidgetClass *chooser = g_type_class_ref(GTK_TYPE_FILE_CHOOSER_DIALOG);
    GtkWidgetClass *dialog = g_type_class_ref(GTK_TYPE_DIALOG);
    GtkWidgetClass *window = g_type_class_ref(GTK_TYPE_WINDOW);

    g_assert_cmpuint(gtk_kiosk_file_chooser_guard_abi(), ==, 1);
    g_assert_true(chooser->show == chooser->map);
    g_assert_true(chooser->show != dialog->show);
    g_assert_true(chooser->map != dialog->map);
    g_assert_true(chooser->destroy != dialog->destroy);
    g_assert_true(dialog->show == window->show);

    g_type_class_unref(chooser);
    g_type_class_unref(dialog);
    g_type_class_unref(window);
}

typedef struct {
    guint responses;
    guint destroyed;
    guint finalized;
} ChooserState;

static void assert_hidden(GtkWidget *widget)
{
    GdkWindow *window = gtk_widget_get_window(widget);

    g_assert_false(gtk_widget_get_visible(widget));
    g_assert_false(gtk_widget_get_mapped(widget));
    /* gtk_window_present() can touch GDK directly. Widget flags alone would
     * miss a native window presented without the usual GTK map path.
     */
    if (window != NULL) {
        g_assert_false(gdk_window_is_visible(window));
        g_assert_false(gdk_window_is_viewable(window));
    }
}

static void on_visible_changed(GObject *object, GParamSpec *pspec, gpointer data)
{
    (void)pspec;
    (void)data;
    assert_hidden(GTK_WIDGET(object));
}

static void on_response(GtkDialog *dialog, gint response, gpointer data)
{
    ChooserState *state = data;

    g_assert_cmpint(response, ==, GTK_RESPONSE_CANCEL);
    assert_hidden(GTK_WIDGET(dialog));
    state->responses++;
    /* Chromium destroys the native chooser from its response callback. */
    gtk_widget_destroy(GTK_WIDGET(dialog));
}

static void on_destroy(GtkWidget *widget, gpointer data)
{
    ChooserState *state = data;

    assert_hidden(widget);
    state->destroyed++;
}

static void on_finalized(gpointer data, GObject *object)
{
    ChooserState *state = data;

    (void)object;
    state->finalized++;
}

static GtkWidget *new_chooser(ChooserState *state)
{
    GtkWidget *chooser = gtk_file_chooser_dialog_new(
        "Guard lifecycle test", NULL, GTK_FILE_CHOOSER_ACTION_OPEN,
        "_Cancel", GTK_RESPONSE_CANCEL, "_Open", GTK_RESPONSE_ACCEPT, NULL);

    /* Keep an explicit reference after GtkWindow's destroy drops its own. */
    g_object_ref_sink(chooser);
    g_signal_connect(chooser, "notify::visible", G_CALLBACK(on_visible_changed), NULL);
    g_signal_connect(chooser, "response", G_CALLBACK(on_response), state);
    g_signal_connect(chooser, "destroy", G_CALLBACK(on_destroy), state);
    g_object_weak_ref(G_OBJECT(chooser), on_finalized, state);
    /* Chromium realizes the window while setting its transient parent. */
    gtk_widget_realize(chooser);
    g_assert_nonnull(gtk_widget_get_window(chooser));
    assert_hidden(chooser);
    return chooser;
}

static void wait_for_count(guint *count, guint expected)
{
    const gint64 deadline = g_get_monotonic_time() + 5 * G_TIME_SPAN_SECOND;

    while (*count < expected && g_get_monotonic_time() < deadline) {
        if (!g_main_context_iteration(NULL, FALSE))
            g_usleep(1000);
    }
    g_assert_cmpuint(*count, ==, expected);
}

static void check_deferred_cancellation(void)
{
    ChooserState state = {0};
    GtkWidget *chooser = new_chooser(&state);

    gtk_widget_show_all(chooser);
    assert_hidden(chooser);
    gtk_window_present(GTK_WINDOW(chooser));
    assert_hidden(chooser);
    gtk_window_present(GTK_WINDOW(chooser));
    assert_hidden(chooser);
    /* Showing/presenting repeatedly must not synchronously destroy it. */
    g_assert_cmpuint(state.responses, ==, 0);
    g_assert_cmpuint(state.destroyed, ==, 0);

    wait_for_count(&state.responses, 1);
    g_assert_cmpuint(state.destroyed, ==, 1);
    assert_hidden(chooser);
    g_object_unref(chooser);
    wait_for_count(&state.finalized, 1);
    g_assert_cmpuint(state.responses, ==, 1);
    g_print("chooser stays hidden and cancels once after presentation returns\n");
}

static void check_destroy_before_idle(void)
{
    ChooserState state = {0};
    GtkWidget *chooser = new_chooser(&state);

    gtk_window_present(GTK_WINDOW(chooser));
    assert_hidden(chooser);
    g_assert_cmpuint(state.responses, ==, 0);
    /* The browser may close while a cancellation is still queued. */
    gtk_widget_destroy(chooser);
    g_assert_cmpuint(state.destroyed, ==, 1);
    g_object_unref(chooser);
    wait_for_count(&state.finalized, 1);
    g_assert_cmpuint(state.responses, ==, 0);
    g_print("destroying a chooser removes its pending cancellation\n");
}

static void check_plain_dialog(void)
{
    GtkWidget *dialog = gtk_dialog_new();

    g_object_ref_sink(dialog);
    gtk_widget_show_all(dialog);
    gtk_window_present(GTK_WINDOW(dialog));
    g_assert_true(gtk_widget_get_visible(dialog));
    g_assert_true(gtk_widget_get_mapped(dialog));
    g_assert_nonnull(gtk_widget_get_window(dialog));
    g_assert_true(gdk_window_is_visible(gtk_widget_get_window(dialog)));
    g_assert_true(gdk_window_is_viewable(gtk_widget_get_window(dialog)));
    gtk_widget_destroy(dialog);
    g_object_unref(dialog);
    g_print("ordinary GtkDialog still shows and maps\n");
}

int main(int argc, char **argv)
{
    check_types();
    if (argc == 1)
        return 0;

    g_assert_cmpint(argc, ==, 2);
    g_assert_cmpstr(argv[1], ==, "--lifecycle");
    gtk_init(NULL, NULL);
    check_plain_dialog();
    check_deferred_cancellation();
    check_destroy_before_idle();
    return 0;
}
