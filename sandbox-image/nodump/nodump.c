/*
 * Code Factory sandbox: make the agent-server process non-dumpable.
 *
 * The agent's terminal runs as the same user as the agent-server, so without this a command the agent runs (or one a
 * repository talks it into) can read the agent-server's memory through /proc/<pid>/mem and find the model key the
 * server holds (harness eval F2). A non-dumpable process cannot be read, traced or have its environ read by other
 * processes of the same user. Loaded into every process through LD_PRELOAD; it acts only in the agent-server and
 * changes nothing for the agent's own tools.
 */
#include <limits.h>
#include <string.h>
#include <sys/prctl.h>
#include <unistd.h>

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
    }
}
