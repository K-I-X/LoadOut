// Loadout.exe: unpacks the Python runtime + app appended to this exe (once per build)
// into %LOCALAPPDATA%\ModManager\app-<build id>, starts modmanager.py (no console) as
// the local engine, and shows its page in Loadout's own window through WebView2.
// Payload layout, written by pack.py:
//   records: u32 name_len, name (utf-8, '/' separated), u64 data_len, data
//   footer:  u64 payload_start, char build_id[16], char magic[8] = "MODMGR01"
#define _WIN32_WINNT 0x0A00  // Windows 10: per-monitor DPI calls
#include <windows.h>
#include <dwmapi.h>
#include <shellapi.h>
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <wchar.h>
#include <functional>
#include "WebView2.h"

static HWND win;
static ICoreWebView2Controller *ctl;
static ICoreWebView2 *view;
static wchar_t origin[64], pending[1024];  // pending: a Nexus link to hand over once the page has loaded
static bool loaded;
// the engine starts on a worker thread while the window already shows; it reports back with these
enum { ENGINE_READY = WM_APP + 1, ENGINE_FAILED };
static wchar_t g_exe[MAX_PATH], g_base[MAX_PATH], g_dir[MAX_PATH * 2], g_url[600], g_error[4200], g_place[MAX_PATH * 2];
static const wchar_t *status = L"Starting Loadout";
static PROCESS_INFORMATION engine;
static HANDLE engine_in;

static int fail(const wchar_t *msg) {
    MessageBoxW(win, msg, L"Loadout", MB_ICONERROR);
    return 1;
}

static int read_all(FILE *f, void *buf, size_t n) { return fread(buf, 1, n, f) == n; }

static void make_parents(wchar_t *path) {
    for (wchar_t *p = path + 3; *p; p++) {  // + 3 skips "C:\"
        if (*p == L'\\') { *p = 0; CreateDirectoryW(path, NULL); *p = L'\\'; }
    }
}

static int extract(FILE *f, int64_t start, int64_t end, const wchar_t *dir) {
    static char buf[1 << 16];
    char name[1024];
    wchar_t wname[1024], out[2048];
    _fseeki64(f, start, SEEK_SET);
    while (_ftelli64(f) < end) {
        uint32_t nlen; uint64_t dlen;
        if (!read_all(f, &nlen, 4) || nlen >= sizeof name || !read_all(f, name, nlen)) return 0;
        name[nlen] = 0;
        if (!read_all(f, &dlen, 8)) return 0;
        if (!MultiByteToWideChar(CP_UTF8, 0, name, -1, wname, 1024)) return 0;
        for (wchar_t *p = wname; *p; p++) if (*p == L'/') *p = L'\\';
        swprintf(out, 2048, L"%ls\\%ls", dir, wname);
        make_parents(out);
        FILE *o = _wfopen(out, L"wb");
        if (!o) return 0;
        while (dlen) {
            size_t n = dlen < sizeof buf ? (size_t)dlen : sizeof buf;
            if (!read_all(f, buf, n) || fwrite(buf, 1, n, o) != n) { fclose(o); return 0; }
            dlen -= n;
        }
        fclose(o);
    }
    return 1;
}

// a COM callback object around a lambda: WebView2 reports everything through these
template <class I, class... A> struct Callback final : I {
    std::function<HRESULT(A...)> fn;
    ULONG refs = 1;
    Callback(std::function<HRESULT(A...)> f) : fn(f) {}
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID, void **out) override { *out = this; AddRef(); return S_OK; }
    ULONG STDMETHODCALLTYPE AddRef() override { return ++refs; }
    ULONG STDMETHODCALLTYPE Release() override { ULONG n = --refs; if (!n) delete this; return n; }
    HRESULT STDMETHODCALLTYPE Invoke(A... a) override { return fn(a...); }
};

// nxm://game/mods/1/files/2?key=...: only these characters, so it can go into a script string as is
static bool nexus_link(const wchar_t *s) {
    if (wcsncmp(s, L"nxm://", 6) || wcslen(s) >= 1000) return false;
    for (const wchar_t *p = s; *p; p++)
        if (!iswalnum(*p) && !wcschr(L":/?=&._-%", *p)) return false;
    return true;
}

static void hand_over(const wchar_t *link) {
    if (!loaded) { wcscpy(pending, link); return; }
    wchar_t js[1100];
    swprintf(js, 1100, L"window.nxm && window.nxm('%ls')", link);
    view->ExecuteScript(js, nullptr);
}

static void open_in_browser(const wchar_t *uri) {
    if (!wcsncmp(uri, L"https://", 8)) ShellExecuteW(NULL, L"open", uri, NULL, NULL, SW_SHOWNORMAL);
}

static void no_webview() {
    if (MessageBoxW(win, L"Loadout needs Microsoft Edge WebView2, which comes with Windows 11 and updated Windows 10.\n\n"
                         L"Download it from Microsoft now?", L"Loadout", MB_ICONWARNING | MB_YESNO) == IDYES)
        open_in_browser(L"https://go.microsoft.com/fwlink/p/?LinkId=2124703");
    DestroyWindow(win);
}

static void start_webview(const wchar_t *dir, const wchar_t *data, const wchar_t *url);

// what the window shows until the page is up: the app icon and one line of status
static void paint_status(HWND h) {
    PAINTSTRUCT ps;
    HDC dc = BeginPaint(h, &ps);
    RECT r; GetClientRect(h, &r);
    HBRUSH bg = CreateSolidBrush(RGB(20, 20, 21));
    FillRect(dc, &r, bg); DeleteObject(bg);
    if (!loaded) {
        UINT dpi = GetDpiForWindow(h);
        int icon = MulDiv(64, dpi, 96), cx = (r.right - icon) / 2, cy = r.bottom / 2 - icon;
        HICON ic = (HICON)LoadImageW(GetModuleHandleW(NULL), MAKEINTRESOURCEW(1), IMAGE_ICON, icon, icon, 0);
        if (ic) { DrawIconEx(dc, cx, cy, ic, icon, icon, 0, NULL, DI_NORMAL); DestroyIcon(ic); }
        NONCLIENTMETRICSW nm = {sizeof nm};
        SystemParametersInfoForDpi(SPI_GETNONCLIENTMETRICS, sizeof nm, &nm, 0, dpi);
        nm.lfMessageFont.lfHeight = -MulDiv(15, dpi, 96);
        HFONT font = CreateFontIndirectW(&nm.lfMessageFont), old = (HFONT)SelectObject(dc, font);
        SetBkMode(dc, TRANSPARENT); SetTextColor(dc, RGB(161, 161, 166));
        RECT t = {0, cy + icon + MulDiv(20, dpi, 96), r.right, r.bottom};
        DrawTextW(dc, status, -1, &t, DT_CENTER | DT_TOP | DT_SINGLELINE | DT_NOPREFIX);
        SelectObject(dc, old); DeleteObject(font);
    }
    EndPaint(h, &ps);
}

static LRESULT CALLBACK wndproc(HWND h, UINT msg, WPARAM w, LPARAM l) {
    switch (msg) {
    case WM_PAINT:
        paint_status(h);
        return 0;
    case ENGINE_READY: {
        wchar_t data[MAX_PATH * 2];
        swprintf(data, MAX_PATH * 2, L"%ls\\ModManager\\window", g_base);
        start_webview(g_dir, data, g_url);
        return 0;
    }
    case ENGINE_FAILED:
        MessageBoxW(h, g_error, L"Loadout", MB_ICONERROR);
        DestroyWindow(h);
        return 0;
    case WM_SIZE:
        if (ctl) { RECT r; GetClientRect(h, &r); ctl->put_Bounds(r); }
        return 0;
    case WM_GETMINMAXINFO:
        ((MINMAXINFO *)l)->ptMinTrackSize = {760, 540};
        return 0;
    case WM_COPYDATA: {  // a second Loadout.exe started by a Nexus link passes it here
        auto *cd = (COPYDATASTRUCT *)l;
        const wchar_t *s = (const wchar_t *)cd->lpData;
        if (cd->dwData == 1 && cd->cbData >= 2 && cd->cbData <= 2000 && !s[cd->cbData / 2 - 1] && nexus_link(s)) hand_over(s);
        return TRUE;
    }
    case WM_CLOSE: {  // next start opens where this one was
        WINDOWPLACEMENT wp = {sizeof wp};
        if (GetWindowPlacement(h, &wp)) {
            FILE *f = _wfopen(g_place, L"wb");
            if (f) { fwrite(&wp, sizeof wp, 1, f); fclose(f); }
        }
        DestroyWindow(h);
        return 0;
    }
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(h, msg, w, l);
}

static void start_webview(const wchar_t *dir, const wchar_t *data, const wchar_t *url) {
    wchar_t dll[MAX_PATH * 2];
    swprintf(dll, MAX_PATH * 2, L"%ls\\WebView2Loader.dll", dir);
    HMODULE m = LoadLibraryW(dll);
    auto create = m ? (decltype(&CreateCoreWebView2EnvironmentWithOptions))(void *)GetProcAddress(m, "CreateCoreWebView2EnvironmentWithOptions") : nullptr;
    static wchar_t target[600];
    wcscpy(target, url);
    using EnvDone = Callback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler, HRESULT, ICoreWebView2Environment *>;
    using CtlDone = Callback<ICoreWebView2CreateCoreWebView2ControllerCompletedHandler, HRESULT, ICoreWebView2Controller *>;
    using NewWin = Callback<ICoreWebView2NewWindowRequestedEventHandler, ICoreWebView2 *, ICoreWebView2NewWindowRequestedEventArgs *>;
    using NavStart = Callback<ICoreWebView2NavigationStartingEventHandler, ICoreWebView2 *, ICoreWebView2NavigationStartingEventArgs *>;
    using NavDone = Callback<ICoreWebView2NavigationCompletedEventHandler, ICoreWebView2 *, ICoreWebView2NavigationCompletedEventArgs *>;
    HRESULT hr = create ? create(nullptr, data, nullptr, new EnvDone([](HRESULT r, ICoreWebView2Environment *env) -> HRESULT {
        if (FAILED(r) || !env) { no_webview(); return S_OK; }
        return env->CreateCoreWebView2Controller(win, new CtlDone([](HRESULT r, ICoreWebView2Controller *c) -> HRESULT {
            if (FAILED(r) || !c) { no_webview(); return S_OK; }
            ctl = c; ctl->AddRef();
            ctl->get_CoreWebView2(&view);
            ICoreWebView2Controller2 *c2;
            if (SUCCEEDED(ctl->QueryInterface(IID_ICoreWebView2Controller2, (void **)&c2))) {
                c2->put_DefaultBackgroundColor({255, 20, 20, 21});  // no white flash before the page paints
                c2->Release();
            }
            ICoreWebView2Settings *st;
            if (SUCCEEDED(view->get_Settings(&st))) {
                // an app window, not a browser: no reload/print/find keys, zoom, swipe-back, autofill or saved passwords
                st->put_AreDevToolsEnabled(FALSE);
                st->put_IsStatusBarEnabled(FALSE);
                st->put_IsZoomControlEnabled(FALSE);
                ICoreWebView2Settings3 *s3;
                if (SUCCEEDED(st->QueryInterface(IID_ICoreWebView2Settings3, (void **)&s3))) { s3->put_AreBrowserAcceleratorKeysEnabled(FALSE); s3->Release(); }
                ICoreWebView2Settings4 *s4;
                if (SUCCEEDED(st->QueryInterface(IID_ICoreWebView2Settings4, (void **)&s4))) {
                    s4->put_IsGeneralAutofillEnabled(FALSE); s4->put_IsPasswordAutosaveEnabled(FALSE); s4->Release();
                }
                ICoreWebView2Settings5 *s5;
                if (SUCCEEDED(st->QueryInterface(IID_ICoreWebView2Settings5, (void **)&s5))) { s5->put_IsPinchZoomEnabled(FALSE); s5->Release(); }
                ICoreWebView2Settings6 *s6;
                if (SUCCEEDED(st->QueryInterface(IID_ICoreWebView2Settings6, (void **)&s6))) { s6->put_IsSwipeNavigationEnabled(FALSE); s6->Release(); }
                st->Release();
            }
            EventRegistrationToken t;
            // links to mod sites open in the browser, not in a bare popup window
            view->add_NewWindowRequested(new NewWin([](ICoreWebView2 *, ICoreWebView2NewWindowRequestedEventArgs *a) -> HRESULT {
                LPWSTR u;
                if (SUCCEEDED(a->get_Uri(&u))) { open_in_browser(u); CoTaskMemFree(u); }
                a->put_Handled(TRUE);
                return S_OK;
            }), &t);
            // the window only ever shows Loadout's own page
            view->add_NavigationStarting(new NavStart([](ICoreWebView2 *, ICoreWebView2NavigationStartingEventArgs *a) -> HRESULT {
                LPWSTR u;
                if (SUCCEEDED(a->get_Uri(&u))) {
                    if (wcsncmp(u, origin, wcslen(origin))) { a->put_Cancel(TRUE); open_in_browser(u); }
                    CoTaskMemFree(u);
                }
                return S_OK;
            }), &t);
            view->add_NavigationCompleted(new NavDone([](ICoreWebView2 *, ICoreWebView2NavigationCompletedEventArgs *) -> HRESULT {
                loaded = true;
                if (*pending) { wchar_t link[1024]; wcscpy(link, pending); *pending = 0; hand_over(link); }
                return S_OK;
            }), &t);
            RECT rc; GetClientRect(win, &rc); ctl->put_Bounds(rc);
            return view->Navigate(target);
        }));
    })) : E_FAIL;
    if (FAILED(hr)) no_webview();
}

static DWORD fail_later(const wchar_t *msg) {
    wcsncpy(g_error, msg, 4199);
    PostMessageW(win, ENGINE_FAILED, 0, 0);
    return 1;
}

// unpack (first start after an update) and start the engine, off the window's thread
static DWORD WINAPI start_engine(void *) {
    wchar_t done[MAX_PATH * 2], cmd[MAX_PATH * 6];
    const wchar_t *exe = g_exe, *base = g_base;
    wchar_t *dir = g_dir;
    FILE *f = _wfopen(exe, L"rb");
    if (!f) return fail_later(L"Can't read Loadout.exe.");

    struct { uint64_t start; char id[16]; char magic[8]; } foot;
    _fseeki64(f, -(int64_t)sizeof foot, SEEK_END);
    int64_t end = _ftelli64(f);
    if (!read_all(f, &foot, sizeof foot) || memcmp(foot.magic, "MODMGR01", 8))
        return fail_later(L"Loadout.exe is damaged. Download it again.");

    swprintf(dir, MAX_PATH * 2, L"%ls\\ModManager\\app-%.16hs", base, foot.id);
    swprintf(done, MAX_PATH * 2, L"%ls\\.complete", dir);

    // .complete is written last, so a run interrupted mid-unpack just unpacks again
    if (GetFileAttributesW(done) == INVALID_FILE_ATTRIBUTES) {
        status = L"Setting up Loadout. This happens once per update";
        InvalidateRect(win, NULL, FALSE);
        swprintf(cmd, MAX_PATH * 6, L"%ls\\x", dir);
        make_parents(cmd);
        if (!extract(f, (int64_t)foot.start, end, dir)) return fail_later(L"Couldn't unpack Loadout. Is the disk full?");
        FILE *d = _wfopen(done, L"wb");
        if (d) fclose(d);
    }
    fclose(f);

    // the engine: pythonw (no console). It prints its address, then runs until we close its stdin.
    SECURITY_ATTRIBUTES sa = {sizeof sa, NULL, TRUE};
    HANDLE out_r, out_w, in_r, in_w;
    if (!CreatePipe(&out_r, &out_w, &sa, 0) || !CreatePipe(&in_r, &in_w, &sa, 0)) return fail_later(L"Couldn't start Loadout.");
    SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0);
    swprintf(cmd, MAX_PATH * 6, L"\"%ls\\pythonw.exe\" \"%ls\\modmanager.py\" --app", dir, dir);
    STARTUPINFOW si = {sizeof si};
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = in_r; si.hStdOutput = out_w; si.hStdError = out_w;
    if (!CreateProcessW(NULL, cmd, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, dir, &si, &engine))
        return fail_later(L"Couldn't start Loadout.");
    CloseHandle(out_w); CloseHandle(in_r);
    engine_in = in_w;
    static char said[4096];
    DWORD got = 0, n;
    while (got < sizeof said - 1 && ReadFile(out_r, said + got, 1, &n, NULL) && n && said[got] != '\n') got++;
    said[got] = 0;
    if (strncmp(said, "http://127.0.0.1:", 17)) {  // it failed: show what it said
        while (got < sizeof said - 1 && ReadFile(out_r, said + got, (DWORD)(sizeof said - 1 - got), &n, NULL) && n) got += n;
        said[got] = 0;
        swprintf(g_error, 4200, L"Loadout couldn't start.\n\n%hs", said);
        PostMessageW(win, ENGINE_FAILED, 0, 0);
        return 1;
    }
    wchar_t *url = g_url;
    MultiByteToWideChar(CP_UTF8, 0, said, -1, url, 600);
    if (wchar_t *cr = wcschr(url, L'\r')) *cr = 0;
    wcsncpy(origin, url, 63);
    if (wchar_t *slash = wcschr(origin + 7, L'/')) slash[1] = 0;  // "http://127.0.0.1:port/"

    status = L"Loading your library";
    InvalidateRect(win, NULL, FALSE);
    PostMessageW(win, ENGINE_READY, 0, 0);
    return 0;
}

int wmain(int argc, wchar_t **argv) {
    const wchar_t *link = argc > 1 && nexus_link(argv[1]) ? argv[1] : nullptr;
    // one Loadout at a time: bring the open window forward and pass it the link
    CreateMutexW(NULL, TRUE, L"Local\\Loadout.App");
    if (GetLastError() == ERROR_ALREADY_EXISTS) {
        HWND other = NULL;
        for (int i = 0; i < 100 && !(other = FindWindowW(L"LoadoutWindow", NULL)); i++) Sleep(100);
        if (!other) return 0;
        if (link) {
            COPYDATASTRUCT cd = {1, (DWORD)((wcslen(link) + 1) * sizeof(wchar_t)), (void *)link};
            SendMessageW(other, WM_COPYDATA, 0, (LPARAM)&cd);
        }
        if (IsIconic(other)) ShowWindow(other, SW_RESTORE);
        SetForegroundWindow(other);
        return 0;
    }

    if (!GetModuleFileNameW(NULL, g_exe, MAX_PATH)) return fail(L"Can't find my own file.");
    if (!GetEnvironmentVariableW(L"LOCALAPPDATA", g_base, MAX_PATH)) return fail(L"LOCALAPPDATA is not set.");
    swprintf(g_place, MAX_PATH * 2, L"%ls\\ModManager\\window.pos", g_base);
    if (link) wcscpy(pending, link);
    SetEnvironmentVariableW(L"LOADOUT_EXE", g_exe);  // for the Nexus link handler

    WNDCLASSEXW wc = {sizeof wc};
    wc.lpfnWndProc = wndproc;
    wc.hInstance = GetModuleHandleW(NULL);
    wc.hIcon = LoadIconW(wc.hInstance, MAKEINTRESOURCEW(1));
    wc.hCursor = LoadCursorW(NULL, (LPCWSTR)IDC_ARROW);
    wc.hbrBackground = CreateSolidBrush(RGB(20, 20, 21));
    wc.lpszClassName = L"LoadoutWindow";
    RegisterClassExW(&wc);
    win = CreateWindowExW(0, L"LoadoutWindow", L"Loadout", WS_OVERLAPPEDWINDOW, CW_USEDEFAULT, CW_USEDEFAULT, 1320, 880, NULL, NULL, wc.hInstance, NULL);
    BOOL dark = TRUE;
    DwmSetWindowAttribute(win, 20, &dark, sizeof dark);  // 20: DWMWA_USE_IMMERSIVE_DARK_MODE, a dark title bar
    WINDOWPLACEMENT wp;
    FILE *pf = _wfopen(g_place, L"rb");
    bool placed = pf && fread(&wp, sizeof wp, 1, pf) == 1 && wp.length == sizeof wp;
    if (pf) fclose(pf);
    if (placed) {  // SetWindowPlacement keeps it on a monitor that is still there
        wp.showCmd = wp.showCmd == SW_SHOWMAXIMIZED ? SW_SHOWMAXIMIZED : SW_SHOWNORMAL;
        SetWindowPlacement(win, &wp);
    } else ShowWindow(win, SW_SHOWNORMAL);
    UpdateWindow(win);

    CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    HANDLE worker = CreateThread(NULL, 0, start_engine, NULL, 0, NULL);
    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) { TranslateMessage(&msg); DispatchMessageW(&msg); }

    WaitForSingleObject(worker, 60000);  // it may still be unpacking: let it finish cleanly
    if (engine_in) {
        CloseHandle(engine_in);  // tells the engine to finish what it's doing and quit
        WaitForSingleObject(engine.hProcess, 60000);
    }
    return 0;
}
