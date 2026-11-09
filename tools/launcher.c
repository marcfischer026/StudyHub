/* The executable inside UniVerse.app: starts Python *in this process* with "-m universe".
 *
 * A shell script that execs Python would hand the Dock, the menu bar and the microphone
 * permission to "Python". Running the interpreter here keeps them with UniVerse: its own
 * icon and name, and macOS asks for the microphone on behalf of UniVerse and remembers it.
 *
 * tools/install_app.py compiles this with the paths filled in:
 *   APP_DIR   the folder with universe/ and .venv   CHANNEL   "stable" or "dev"
 *   DATA_DIR  UNIVERSE_DATA_DIR to set, or ""
 */
#include <Python.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#ifndef APP_DIR
#error "compile with -DAPP_DIR=..., see tools/install_app.py"
#endif

/* KEY=VALUE lines (optional keys such as UNIVERSE_API_KEY); anything else is skipped. */
static void load_env(const char *path) {
    FILE *file = fopen(path, "r");
    char line[4096];
    if (!file) return;
    while (fgets(line, sizeof line, file)) {
        char *key = line + strspn(line, " \t");
        char *equals = strchr(key, '=');
        if (*key == '#' || !equals) continue;
        *equals = '\0';
        char *value = equals + 1;
        value[strcspn(value, "\r\n")] = '\0';
        size_t length = strlen(value);
        if (length >= 2 && (value[0] == '"' || value[0] == '\'') && value[length - 1] == value[0]) {
            value[length - 1] = '\0';
            value++;
        }
        if (strncmp(key, "export ", 7) == 0) key += 7;
        if (*key && *value) setenv(key, value, 1);
    }
    fclose(file);
}

int main(void) {
    const char *home = getenv("HOME") ? getenv("HOME") : "";
    char path[8192];

    setenv("UNIVERSE_CHANNEL", CHANNEL, 1);
    if (DATA_DIR[0]) setenv("UNIVERSE_DATA_DIR", DATA_DIR, 1);
    /* Apps started from the Dock get a bare PATH: whisper-cli, ffmpeg and git live in Homebrew's. */
    snprintf(path, sizeof path, "/opt/homebrew/bin:/usr/local/bin:%s", getenv("PATH") ? getenv("PATH") : "/usr/bin:/bin");
    setenv("PATH", path, 1);
    load_env(APP_DIR "/.env");
    snprintf(path, sizeof path, "%s/.config/universe/env", home);
    load_env(path);

    snprintf(path, sizeof path, "%s/Library/Logs/UniVerse", home);
    mkdir(path, 0755);
    snprintf(path, sizeof path, "%s/Library/Logs/UniVerse/" CHANNEL ".log", home);
    if (freopen(path, "a", stdout)) setvbuf(stdout, NULL, _IOLBF, 0);
    if (freopen(path, "a", stderr)) setvbuf(stderr, NULL, _IONBF, 0);

    if (chdir(APP_DIR) != 0 || access(APP_DIR "/.venv/bin/python", X_OK) != 0) {
        system("osascript -e 'display alert \"UniVerse cannot start\" message \"Its files are missing. "
               "Run tools/install_app.py from the UniVerse repository again.\"'");
        return 1;
    }
    /* Makes this interpreter use the app's virtual environment, as its own python would. */
    setenv("__PYVENV_LAUNCHER__", APP_DIR "/.venv/bin/python", 1);
    char *arguments[] = {"UniVerse", "-m", "universe", NULL};
    return Py_BytesMain(3, arguments);
}
