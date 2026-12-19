#include <mint/osbind.h>
#include <stdio.h>

static long launch(char *application, char *document)
{
    char *args[] = {"C:\\PARAMAC.ELF", "--headless", "--logtraps",
                    "--logtraps-filter=SysBeep,Delay,ExitToShell", application, document, NULL};
    char *env[] = {NULL};
    return Pexecve(0, args[0], args, env);
}

int main(void)
{
    puts("ParaMac smoke: BEGIN");
    long smoke = launch("C:\\SMOKE.BIN", NULL);
    printf("ParaMac smoke: guest exit %ld\n", smoke);
    if(smoke != 0)
        return 1;

#if defined(__m68k__)
    puts("ParaMac smoke: PPC BEGIN");
    long ppc = launch("C:\\PPC.BIN", NULL);
    printf("ParaMac smoke: PPC exit %ld\n", ppc);
    if(ppc != 0)
        return 1;
#endif

    long missing = launch("MISSING.BIN", NULL);
    long document = launch("DOCUMENT.TXT", NULL);
    long damaged = launch("DAMAGED.BIN", NULL);
    long missing_document = launch("SMOKE.BIN", "MISSING.TXT");
    printf("ParaMac smoke: rejected exits %ld %ld %ld %ld\n",
           missing, document, damaged, missing_document);
    return missing != 1 || document != 1 || damaged != 1 || missing_document != 1;
}
