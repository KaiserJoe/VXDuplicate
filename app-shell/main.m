// 绿泡分身管理 — 原生窗口壳(Objective-C)
// 职责: 提供独立窗口(WKWebView), 并托管 Python 本地服务的启动与退出清理。
// 不承载业务逻辑; 业务全部在 Resources/server 内置运行时与 page.html。

#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

static NSString *const kAppName = @"绿泡分身管理";
static NSString *const kBaseURL = @"http://127.0.0.1:8799";
static NSString *const kAPIShutdown = @"http://127.0.0.1:8799/api/shutdown";
static NSString *const kAPIStatus = @"http://127.0.0.1:8799/api/ping";

#pragma mark - 日志

static NSURL *LogFileURL(void) {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSURL *lib = [[fm URLsForDirectory:NSLibraryDirectory inDomains:NSUserDomainMask] firstObject];
    NSURL *dir = [lib URLByAppendingPathComponent:[NSString stringWithFormat:@"Logs/%@", kAppName]
                                      isDirectory:YES];
    [fm createDirectoryAtURL:dir withIntermediateDirectories:YES attributes:nil error:NULL];
    return [dir URLByAppendingPathComponent:@"manager.log"];
}

static void AppendLog(NSString *fmt, ...) {
    va_list args;
    va_start(args, fmt);
    NSString *message = [[NSString alloc] initWithFormat:fmt arguments:args];
    va_end(args);

    NSISO8601DateFormatter *fmtDate = [[NSISO8601DateFormatter alloc] init];
    NSString *line = [NSString stringWithFormat:@"[%@] %@\n", [fmtDate stringFromDate:[NSDate date]], message];
    NSData *data = [line dataUsingEncoding:NSUTF8StringEncoding];

    NSURL *url = LogFileURL();
    if (![[NSFileManager defaultManager] fileExistsAtPath:url.path]) {
        [data writeToURL:url atomically:YES];
        return;
    }
    NSFileHandle *handle = [NSFileHandle fileHandleForWritingAtPath:url.path];
    if (!handle) return;
    @try {
        [handle seekToEndOfFile];
        [handle writeData:data];
    } @catch (NSException *e) {
        // 日志写入失败不影响主流程
    } @finally {
        [handle closeFile];
    }
}

static NSString *LogTail(NSUInteger lines) {
    NSString *text = [NSString stringWithContentsOfURL:LogFileURL()
                                              encoding:NSUTF8StringEncoding
                                                 error:NULL];
    if (!text.length) return @"(日志为空)";
    NSArray *all = [text componentsSeparatedByString:@"\n"];
    if (all.count <= lines) return text;
    return [[all subarrayWithRange:NSMakeRange(all.count - lines, lines)] componentsJoinedByString:@"\n"];
}

#pragma mark - HTTP

static BOOL PostOrGetIsOK(NSURL *url, BOOL isPost) {
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:url];
    req.timeoutInterval = 1.5;
    if (isPost) {
        req.HTTPMethod = @"POST";
        [req setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
        req.HTTPBody = [@"{}" dataUsingEncoding:NSUTF8StringEncoding];
    }
    __block BOOL ok = NO;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    [[[NSURLSession sharedSession] dataTaskWithRequest:req
                                    completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
        if ([resp isKindOfClass:[NSHTTPURLResponse class]] &&
            ((NSHTTPURLResponse *)resp).statusCode == 200) {
            ok = YES;
        }
        dispatch_semaphore_signal(sem);
    }] resume];
    dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.0 * NSEC_PER_SEC)));
    return ok;
}

static BOOL ServerIsReady(void) {
    return PostOrGetIsOK([NSURL URLWithString:kAPIStatus], NO);
}

static void CallShutdown(void) {
    PostOrGetIsOK([NSURL URLWithString:kAPIShutdown], YES);
}

#pragma mark - Python 与服务进程

// 组装启动命令: 优先内置打包运行时(零依赖), 回退系统 Python 跑源码
static BOOL ResolveServerCommand(NSString **outPath, NSArray<NSString *> **outArgs) {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *res = [[NSBundle mainBundle] resourcePath];
    if (res) {
        NSString *bin = [res stringByAppendingPathComponent:@"server/server"];
        if ([fm isExecutableFileAtPath:bin]) {
            if (outPath) *outPath = bin;
            if (outArgs) *outArgs = @[];
            return YES;
        }
    }
    for (NSString *path in @[@"/usr/bin/python3",
                             @"/opt/homebrew/bin/python3",
                             @"/usr/local/bin/python3"]) {
        if ([fm isExecutableFileAtPath:path]) {
            if (outPath) *outPath = path;
            if (outArgs) *outArgs = @[@"server.py"];
            return YES;
        }
    }
    return NO;
}

static NSTask *StartServer(void) {
    NSString *exe = nil;
    NSArray<NSString *> *args = nil;
    NSString *res = [[NSBundle mainBundle] resourcePath];
    if (!res || !ResolveServerCommand(&exe, &args)) return nil;

    NSTask *task = [[NSTask alloc] init];
    task.executableURL = [NSURL fileURLWithPath:exe];
    task.arguments = args;
    task.currentDirectoryURL = [NSURL fileURLWithPath:res];

    NSMutableDictionary *env = [[[NSProcessInfo processInfo] environment] mutableCopy];
    [env removeObjectForKey:@"PYTHONHOME"];
    [env removeObjectForKey:@"PYTHONPATH"];
    task.environment = env;

    NSURL *logURL = LogFileURL();
    if (![[NSFileManager defaultManager] fileExistsAtPath:logURL.path]) {
        [[NSData data] writeToURL:logURL atomically:YES];
    }
    NSFileHandle *handle = [NSFileHandle fileHandleForWritingAtPath:logURL.path];
    if (handle) {
        [handle seekToEndOfFile];
        task.standardOutput = handle;
        task.standardError = handle;
    }

    @try {
        [task launch];
        AppendLog(@"已启动本地服务: %@ %@", exe, [args componentsJoinedByString:@" "]);
        return task;
    } @catch (NSException *e) {
        AppendLog(@"启动本地服务失败: %@", e.reason);
        return nil;
    }
}

#pragma mark - AppDelegate

@interface AppDelegate : NSObject <NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate>
@property (strong) NSWindow *window;
@property (strong) WKWebView *webView;
@property (strong) NSTextField *statusLabel;
@property (strong) NSTask *serverTask;
@property (assign) BOOL startedServerHere;
@property (assign) BOOL terminating;
@property (assign) NSInteger autoRestarts;
@property (assign) NSInteger pollCount;
@property (assign) NSInteger navRetries;
@end

@implementation AppDelegate

- (void)applicationDidFinishLaunching:(NSNotification *)note {
    [self buildMenu];
    [self buildWindow];
    [self bootstrap];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return YES;   // 关闭窗口 = 退出应用
}

- (void)applicationWillTerminate:(NSNotification *)note {
    self.terminating = YES;   // 主动退出: 不触发服务自动重启
    if (self.startedServerHere) {
        AppendLog(@"应用退出, 关闭本地服务");
        CallShutdown();
    }
    if (self.serverTask && self.serverTask.isRunning) {
        [self.serverTask terminate];
    }
}

#pragma mark 菜单

- (void)buildMenu {
    NSMenu *mainMenu = [[NSMenu alloc] init];

    NSMenuItem *appItem = [[NSMenuItem alloc] init];
    NSMenu *appMenu = [[NSMenu alloc] init];
    [appMenu addItemWithTitle:[NSString stringWithFormat:@"关于%@", kAppName]
                       action:@selector(orderFrontStandardAboutPanel:)
                keyEquivalent:@""];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:[NSString stringWithFormat:@"隐藏%@", kAppName]
                       action:@selector(hide:)
                keyEquivalent:@"h"];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:[NSString stringWithFormat:@"退出%@", kAppName]
                       action:@selector(terminate:)
                keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    [mainMenu addItem:appItem];

    NSMenuItem *editItem = [[NSMenuItem alloc] init];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"编辑"];
    [editMenu addItemWithTitle:@"撤销" action:@selector(undo:) keyEquivalent:@"z"];
    [editMenu addItemWithTitle:@"重做" action:@selector(redo:) keyEquivalent:@"Z"];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItemWithTitle:@"剪切" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"拷贝" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"粘贴" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"全选" action:@selector(selectAll:) keyEquivalent:@"a"];
    editItem.submenu = editMenu;
    [mainMenu addItem:editItem];

    NSMenuItem *viewItem = [[NSMenuItem alloc] init];
    NSMenu *viewMenu = [[NSMenu alloc] initWithTitle:@"显示"];
    [viewMenu addItemWithTitle:@"重新载入" action:@selector(reloadPage) keyEquivalent:@"r"];
    [viewMenu addItemWithTitle:@"打开日志目录" action:@selector(openLogFolder) keyEquivalent:@""];
    viewItem.submenu = viewMenu;
    [mainMenu addItem:viewItem];

    [NSApp setMainMenu:mainMenu];
}

- (void)reloadPage {
    [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:kBaseURL]]];
}

- (void)openLogFolder {
    [[NSWorkspace sharedWorkspace] activateFileViewerSelectingURLs:@[LogFileURL()]];
}

#pragma mark 窗口

- (void)buildWindow {
    NSRect rect = NSMakeRect(0, 0, 1100, 760);
    self.window = [[NSWindow alloc] initWithContentRect:rect
                                              styleMask:(NSWindowStyleMaskTitled |
                                                         NSWindowStyleMaskClosable |
                                                         NSWindowStyleMaskMiniaturizable |
                                                         NSWindowStyleMaskResizable)
                                                backing:NSBackingStoreBuffered
                                                  defer:NO];
    self.window.title = kAppName;
    self.window.minSize = NSMakeSize(900, 640);
    self.window.delegate = self;
    // 定位到鼠标所在屏幕: 主屏判定在多显示器下不可靠, 容易出现窗口落在另一块屏或屏幕外
    NSPoint mouse = [NSEvent mouseLocation];
    NSScreen *screen = nil;
    for (NSScreen *s in [NSScreen screens]) {
        if (NSPointInRect(mouse, [s frame])) { screen = s; break; }
    }
    if (!screen) screen = [NSScreen mainScreen] ?: [[NSScreen screens] firstObject];
    if (screen) {
        NSRect vis = screen.visibleFrame;
        CGFloat w = MIN(rect.size.width, vis.size.width);
        CGFloat h = MIN(rect.size.height, vis.size.height);
        CGFloat x = vis.origin.x + (vis.size.width - w) / 2.0;
        CGFloat y = vis.origin.y + (vis.size.height - h) / 2.0;
        [self.window setFrame:NSMakeRect(x, y, w, h) display:NO];
    } else {
        [self.window center];
    }

    NSView *container = [[NSView alloc] initWithFrame:rect];

    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    [config.preferences setValue:@YES forKey:@"developerExtrasEnabled"];
    self.webView = [[WKWebView alloc] initWithFrame:rect configuration:config];
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.webView.navigationDelegate = self;
    self.webView.UIDelegate = self;   // 页面里的 alert/confirm/prompt 需要它才会弹出
    @try {
        [self.webView setValue:@NO forKey:@"drawsBackground"];   // 避免加载瞬间白闪
    } @catch (NSException *e) {}
    [container addSubview:self.webView];

    self.statusLabel = [NSTextField labelWithString:@"正在启动本地服务…"];
    self.statusLabel.font = [NSFont systemFontOfSize:13];
    self.statusLabel.textColor = [NSColor secondaryLabelColor];
    self.statusLabel.alignment = NSTextAlignmentCenter;
    self.statusLabel.frame = NSMakeRect(0, rect.size.height / 2 - 10, rect.size.width, 20);
    self.statusLabel.autoresizingMask = NSViewWidthSizable | NSViewMinYMargin | NSViewMaxYMargin;
    [container addSubview:self.statusLabel];

    self.window.contentView = container;
    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)setStatus:(NSString *)text {
    self.statusLabel.stringValue = text;
    self.statusLabel.hidden = NO;
}

#pragma mark 启动流程

- (void)bootstrap {
    if (ServerIsReady()) {
        // 已有服务在跑(例如上次异常退出), 直接接管界面; 退出时不负责关闭
        self.startedServerHere = NO;
        AppendLog(@"检测到已有本地服务, 直接连接");
        [self loadPage];
        return;
    }
    NSString *exe = nil;
    NSArray<NSString *> *args = nil;
    if (!ResolveServerCommand(&exe, &args)) {
        [self showFatal:@"应用包不完整"
                 detail:@"应用内既没有内置运行时，也找不到系统 Python 3。\n\n"
                        @"请重新下载完整的「绿泡分身管理.app」；若从源码运行，"
                        @"请先在终端执行 xcode-select --install 安装命令行工具。"];
        return;
    }
    self.serverTask = StartServer();
    if (!self.serverTask) {
        [self showFatal:@"本地服务启动失败"
                 detail:@"无法拉起本地服务。请打开菜单「显示 → 打开日志目录」查看 manager.log 后反馈。"];
        return;
    }
    self.startedServerHere = YES;
    [self attachServerMonitor];
    self.pollCount = 0;
    [self waitForServer];
}

- (void)waitForServer {
    self.pollCount += 1;
    if (ServerIsReady()) {
        self.autoRestarts = 0;
        [self loadPage];
        return;
    }
    if (self.pollCount >= 33) {   // 约 10 秒
        BOOL exited = (self.serverTask && !self.serverTask.isRunning);
        NSString *detail;
        if (exited) {
            detail = [NSString stringWithFormat:
                      @"本地服务启动后立即退出了。\n\n常见原因：端口 8799 被其他程序占用。\n\n最近日志：\n%@",
                      LogTail(12)];
        } else {
            detail = [NSString stringWithFormat:
                      @"本地服务没有在预期时间内就绪。\n\n日志位置：%@",
                      LogFileURL().path];
        }
        [self showFatal:@"本地服务未就绪" detail:detail];
        return;
    }
    __weak AppDelegate *weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.3 * NSEC_PER_SEC)),
                   dispatch_get_main_queue(), ^{
        [weakSelf waitForServer];
    });
}

- (void)loadPage {
    [self setStatus:@"正在加载界面…"];
    [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:kBaseURL]]];
}

#pragma mark 服务进程守护

- (void)attachServerMonitor {
    __weak AppDelegate *weakSelf = self;
    self.serverTask.terminationHandler = ^(NSTask *task) {
        dispatch_async(dispatch_get_main_queue(), ^{
            [weakSelf serverDidExit];
        });
    };
}

// 服务进程意外退出时自动重新拉起, 页面随后自动刷新, 用户无感
- (void)serverDidExit {
    if (self.terminating) return;            // App 主动退出, 正常结束
    if (!self.startedServerHere) return;     // 服务不是本 App 启动的, 不接管
    if (self.autoRestarts >= 3) {            // 连续崩溃: 停止循环, 暴露日志
        AppendLog(@"本地服务连续异常退出 3 次, 停止自动重启");
        [self showFatal:@"本地服务反复异常退出"
                 detail:[NSString stringWithFormat:
                         @"已自动重启 %ld 次仍未恢复。\n\n常见原因：端口 8799 被其他程序占用。\n\n最近日志：\n%@",
                         (long)self.autoRestarts, LogTail(12)]];
        return;
    }
    self.autoRestarts += 1;
    AppendLog(@"本地服务意外退出, 第 %ld 次自动重启", (long)self.autoRestarts);
    [self setStatus:@"本地服务已断开，正在自动恢复…"];

    NSString *exe = nil;
    NSArray<NSString *> *args = nil;
    if (!ResolveServerCommand(&exe, &args)) {
        [self showFatal:@"应用包不完整"
                 detail:@"找不到内置运行时，请重新下载完整的「绿泡分身管理.app」。"];
        return;
    }
    self.serverTask = StartServer();
    if (!self.serverTask) {
        [self showFatal:@"本地服务启动失败"
                 detail:@"无法拉起本地服务。请打开菜单「显示 → 打开日志目录」查看 manager.log 后反馈。"];
        return;
    }
    [self attachServerMonitor];
    self.pollCount = 0;
    [self waitForServer];
}

#pragma mark WKNavigationDelegate

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    self.statusLabel.hidden = YES;
}

- (void)webView:(WKWebView *)webView
    didFailProvisionalNavigation:(WKNavigation *)navigation
                       withError:(NSError *)error {
    // 服务刚就绪时偶发连接被拒, 重试几次
    if (self.navRetries < 6) {
        self.navRetries += 1;
        __weak AppDelegate *weakSelf = self;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.5 * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
            [weakSelf loadPage];
        });
    } else {
        [self setStatus:@"界面加载失败，请点菜单「显示 → 重新载入」重试"];
    }
}

#pragma mark WKUIDelegate (页面 alert / confirm / prompt)

// WKWebView 默认不实现这三个方法: 页面里的 confirm 静默返回 false、prompt 返回 null,
// 表现为「点按钮没反应」。用系统弹窗补齐, 必须回调 completionHandler 否则 JS 会一直等待。

- (void)webView:(WKWebView *)webView
    runJavaScriptAlertPanelWithMessage:(NSString *)message
                      initiatedByFrame:(WKFrameInfo *)frame
                     completionHandler:(void (^)(void))completionHandler {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = kAppName;
    alert.informativeText = message ?: @"";
    [alert addButtonWithTitle:@"好"];
    [alert beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse resp) {
        completionHandler();
    }];
}

- (void)webView:(WKWebView *)webView
    runJavaScriptConfirmPanelWithMessage:(NSString *)message
                         initiatedByFrame:(WKFrameInfo *)frame
                        completionHandler:(void (^)(BOOL result))completionHandler {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = kAppName;
    alert.informativeText = message ?: @"";
    [alert addButtonWithTitle:@"确定"];
    [alert addButtonWithTitle:@"取消"];
    [alert beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse resp) {
        completionHandler(resp == NSAlertFirstButtonReturn);
    }];
}

- (void)webView:(WKWebView *)webView
    runJavaScriptTextInputPanelWithPrompt:(NSString *)prompt
                              defaultText:(NSString *)defaultText
                         initiatedByFrame:(WKFrameInfo *)frame
                        completionHandler:(void (^)(NSString *result))completionHandler {
    NSAlert *alert = [[NSAlert alloc] init];
    alert.messageText = kAppName;
    alert.informativeText = prompt ?: @"";
    [alert addButtonWithTitle:@"确定"];
    [alert addButtonWithTitle:@"取消"];
    NSTextField *input = [[NSTextField alloc] initWithFrame:NSMakeRect(0, 0, 280, 24)];
    input.stringValue = defaultText ?: @"";
    alert.accessoryView = input;
    [alert.window setInitialFirstResponder:input];
    [alert beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse resp) {
        if (resp == NSAlertFirstButtonReturn) {
            completionHandler(input.stringValue ?: @"");
        } else {
            completionHandler(nil);
        }
    }];
}

#pragma mark 错误提示

- (void)showFatal:(NSString *)title detail:(NSString *)detail {
    AppendLog(@"错误: %@ — %@", title, [detail stringByReplacingOccurrencesOfString:@"\n" withString:@" "]);
    NSAlert *alert = [[NSAlert alloc] init];
    alert.alertStyle = NSAlertStyleWarning;
    alert.messageText = title;
    alert.informativeText = detail;
    [alert addButtonWithTitle:@"打开日志目录"];
    [alert addButtonWithTitle:@"退出"];
    NSModalResponse resp = [alert runModal];
    if (resp == NSAlertFirstButtonReturn) {
        [[NSWorkspace sharedWorkspace] activateFileViewerSelectingURLs:@[LogFileURL()]];
    }
    [NSApp terminate:nil];
}

@end

#pragma mark - main

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        AppDelegate *delegate = [[AppDelegate alloc] init];
        app.delegate = delegate;
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        [app run];
    }
    return 0;
}
