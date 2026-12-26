/* Exécutable principal de « Nokker Desktop.app » (M1) : il LANCE le nœud en processus fils et l'attend, il ne s'efface pas par exec.
 * Pourquoi : la permission « Accessibilité » (TCC) est accordée à l'application, et macOS l'attribue au processus « responsable » de la
 * chaîne ; un exec ferait du nœud le Python du venv (autre identité de code, à accorder à part ou refusée). Ici le parent signé
 * `ch.nokker.desktop` reste le responsable. À MESURER sur le Mac (spike) : si TCC attribue encore l'accès à Terminal ou à sshd, cette
 * hypothèse est fausse. Aucune logique ici : un chemin, trois arguments, les signaux transmis, le code de sortie rendu.
 * Compilation : cc -O2 -Wall -Wextra -o nokker-desktop launcher.c */
#include <errno.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;
static volatile sig_atomic_t child = 0;

static void forward(int sig) {
    if (child > 0) kill((pid_t)child, sig);
}

int main(void) {
    const char *home = getenv("HOME");
    const char *support_env = getenv("NOKKER_DESKTOP_SUPPORT");
    char support[PATH_MAX], python[PATH_MAX], state[PATH_MAX];
    if (support_env && *support_env) {
        if (snprintf(support, sizeof support, "%s", support_env) >= (int)sizeof support) return 64;
    } else {
        if (!home || !*home) { fprintf(stderr, "nokker-desktop : HOME absent\n"); return 64; }
        if (snprintf(support, sizeof support, "%s/Library/Application Support/nokker-desktop", home) >= (int)sizeof support) return 64;
    }
    if (snprintf(python, sizeof python, "%s/venv/bin/python", support) >= (int)sizeof python) return 64;
    if (snprintf(state, sizeof state, "%s/state", support) >= (int)sizeof state) return 64;

    char *argv[] = {python, "-m", "nokker.desktop.node", "--state", state, NULL};
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = forward;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    pid_t pid;
    int rc = posix_spawn(&pid, python, NULL, NULL, argv, environ);
    if (rc != 0) { fprintf(stderr, "nokker-desktop : lancement impossible (%s)\n", strerror(rc)); return 71; }
    child = pid;
    int status = 0;
    for (;;) {
        pid_t w = waitpid(pid, &status, 0);
        if (w == pid) break;
        if (w < 0 && errno != EINTR) return 70;
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 70;
}
