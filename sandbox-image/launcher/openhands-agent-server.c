/*
 * Code Factory sandbox: start the agent-server without unpacking it again.
 *
 * The agent-server is one PyInstaller file of 180 MB that unpacks 310 MB into /tmp every time it starts: seconds of
 * every task, and that much of each sandbox's disk limit. The image holds it unpacked (BUNDLE), and this tells the
 * program's bootloader that the unpacking was done: the environment its own parent process would have given it.
 *
 * It must be named openhands-agent-server: nodump.c, loaded through LD_PRELOAD, keeps the preload and hides the memory
 * only for a process of that name. A shell script here would drop the preload and leave the agent-server readable.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define SERVER "/usr/local/bin/openhands-agent-server"
/* The bootloader takes only a name of "_MEI" and 14 more characters, the first 8 of them hex digits. */
#define BUNDLE "/opt/_MEI00000001agent0"

int main(int argc, char **argv) {
    (void)argc;
    const char *before = getenv("LD_LIBRARY_PATH");
    char libraries[8192];
    int length = before != NULL && *before != '\0'
                     ? snprintf(libraries, sizeof libraries, "%s:%s", BUNDLE, before)
                     : snprintf(libraries, sizeof libraries, "%s", BUNDLE);
    /* Without the bundle (or a path too long to hold), the program unpacks itself as it always did. */
    if (access(BUNDLE "/base_library.zip", R_OK) == 0 && length > 0 && (size_t)length < sizeof libraries) {
        if (before != NULL) {
            setenv("LD_LIBRARY_PATH_ORIG", before, 1);
        }
        setenv("LD_LIBRARY_PATH", libraries, 1);
        setenv("_PYI_ARCHIVE_FILE", SERVER, 1);
        setenv("_PYI_APPLICATION_HOME_DIR", BUNDLE, 1);
        setenv("_PYI_PARENT_PROCESS_LEVEL", "0", 1);
        setenv("_PYI_LINUX_PROCESS_NAME", "openhands-agent", 1);
    }
    argv[0] = (char *)SERVER;
    execv(SERVER, argv);
    perror("openhands-agent-server launcher");
    return 127;
}
