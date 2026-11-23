#include <dlfcn.h>
#include <stdbool.h>

typedef void (*SetQtAttribute)(int, bool);

__attribute__((constructor))
static void useWindowMenus(void)
{
    SetQtAttribute setAttribute = (SetQtAttribute)dlsym(
        RTLD_DEFAULT, "_ZN16QCoreApplication12setAttributeEN2Qt20ApplicationAttributeEb");
    if (setAttribute)
        setAttribute(6, true); /* Qt::AA_DontUseNativeMenuBar */
}
