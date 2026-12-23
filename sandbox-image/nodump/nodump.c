/*
 * Code Factory sandbox: make the agent-server process non-dumpable.
 *
 * The agent's terminal runs as the same user as the agent-server, so without this a command the agent runs (or one a
 * repository talks it into) can read the agent-server's memory through /proc/<pid>/mem and find the model key the
 * server holds (harness eval F2). A non-dumpable process cannot be read, traced or have its environ read by other
 * processes of the same user. Loaded into every process through LD_PRELOAD.
 *
 * Only two kinds of process keep LD_PRELOAD: pid 1 (tini), which must pass it to the agent-server, and the
 * agent-server, which must pass it to its own (PyInstaller) child process. Every other process drops it from its
 * environment as soon as it loads, before its main reads it, so nothing the agent runs inherits the preload.
 * AddressSanitizer refuses to start under any preload ("ASan runtime does not come first"), so with the variable
 * inherited a C or C++ project's sanitizer build failed in every sandbox (coding eval C13, D-33). The agent's shell
 * is not a child of the agent-server: it runs under a tmux server (a daemon, child of tini), and the SDK copies the
 * agent-server's environment, LD_PRELOAD included, into the tmux session.
 */
#include <limits.h>
#include <string.h>
#include <sys/prctl.h>
#include <unistd.h>

extern char **environ;

/* Removes LD_PRELOAD from the environment array itself. Not unsetenv(): bash defines its own unsetenv, which wins over
 * libc's, works on bash's variable table, and does nothing before bash's main has built it. Bash's main then reads
 * this array (its envp), so the entry must be gone from it. */
static void drop_preload(void) {
    if (environ == NULL) {
        return;
    }
    char **out = environ;
    for (char **in = environ; *in != NULL; in++) {
        if (strncmp(*in, "LD_PRELOAD=", 11) != 0) {
            *out++ = *in;
        }
    }
    *out = NULL;
}

__attribute__((constructor)) static void codefactory_nodump(void) {
    char exe[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", exe, sizeof exe - 1);
    if (n <= 0) {
        return;
    }
    exe[n] = '\0';
    const char *base = strrchr(exe, '/');
    base = base ? base + 1 : exe;
    if (strcmp(base, "openhands-agent-server") == 0) {
        prctl(PR_SET_DUMPABLE, 0, 0, 0, 0);
    } else if (getpid() != 1) {
        drop_preload();
    }
}
