/* This executable also requires the loader as DT_NEEDED, so a missing preload
 * cannot be silently ignored during the launcher's startup preflight.
 */
extern void kiosk_gtk_guard_check(void);

int main(void)
{
    kiosk_gtk_guard_check();
    return 0;
}
