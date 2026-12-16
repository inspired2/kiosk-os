/* Inspect the compiled type methods without constructing a window, opening a
 * display, or calling gtk_init(). This also checks that plain GtkDialog, used
 * by the restricted portal UI, retains its ordinary show/map behavior.
 */
#include <gtk/gtk.h>

int main(void)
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
    return 0;
}
