/*
 * Code Factory sandbox: make the agent-server process non-dumpable.
 *
 * The agent's terminal runs as the same user as the agent-server, so without this a command the agent runs (or one a
 * repository talks it into) can read the agent-server's memory through /proc/<pid>/mem and find the model key the
 * server holds (harness eval F2). A non-dumpable process cannot be read, traced or have its environ read by other
 * processes of the same user. Loaded into every process through LD_PRELOAD.
 *
 * A process the agent-server starts (the agent's terminal) drops LD_PRELOAD from its environment as soon as it
 * loads, before its main reads it, so nothing the agent runs inherits the preload. AddressSanitizer refuses to start
 * under any preload ("ASan runtime does not come first"), so with the variable inherited a C or C++ project's
 * sanitizer build failed in every sandbox (coding eval C13, D-33). Every other process keeps it: tini must pass it to
 * the agent-server, and the agent-server to its own child process, or they would not be protected.
 */
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <unistd.h>

/* The agent-server's processes are named "openhands-agent" (the kernel keeps 15 characters of a name). A process's
 * comm stays readable when it is non-dumpable, unlike its exe link. */
static int parent_is_agent_server(void) {
    char path[64];
    char comm[32] = {0};
    snprintf(path, sizeof path, "/proc/%d/comm", (int)getppid());
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return 0;
    }
    ssize_t n = read(fd, comm, sizeof comm - 1);
    close(fd);
    return n > 0 && strncmp(comm, "openhands-agent", 15) == 0;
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
    } else if (parent_is_agent_server()) {
        unsetenv("LD_PRELOAD");
    }
}
