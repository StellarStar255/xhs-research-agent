"""Optional offline Chrome integration check: XHS_BROWSER_TEST=1 unittest discover."""
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch

from test_optimizations import IsolatedTest
from xhs_reader import agent, server, settings, twitter


@unittest.skipUnless(os.environ.get('XHS_BROWSER_TEST') == '1', 'optional local Chrome check')
class FrontendTests(IsolatedTest):
    def open_history(self, page):
        if page.locator('#historyToast').is_visible():
            page.locator('#historyToastClose').click()
        page.locator('#gear').click()
        page.locator('#historyManage').click()

    def setUp(self):
        super().setUp()
        from xhs_reader import suggestions
        self.stack.enter_context(patch.object(suggestions, 'get', return_value={
            'items': [], 'personal': False, 'pending': False, 'revision': '', 'failed': False}))

    def test_qr_opens_and_login_is_detected_without_account_endpoint(self):
        from contextlib import nullcontext
        from playwright.sync_api import sync_playwright
        from xhs_reader import scraper

        html = """<button>登录</button><script>
        window.__INITIAL_STATE__ = {user: {loggedIn: {_value: false}}};
        document.querySelector('button').onclick = () => {
          document.body.insertAdjacentHTML('beforeend', '<p>扫码</p><p>小红书如何扫码</p>');
          window.__INITIAL_STATE__.user = {
            loggedIn: {_value: true}, userInfo: {_value: {nickname: '扫码测试', user_id: 'fixture'}}
          };
        };
        </script>"""
        home = 'https://login-fixture.test/explore'
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            context = browser.new_context()
            try:
                page = context.new_page()
                page.route(home, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
                with patch.object(scraper, 'HOME', home), \
                     patch.object(scraper, 'browser', return_value=nullcontext(context)):
                    result = scraper.login(timeout_s=5)
                    self.assertEqual(result['nickname'], '扫码测试')
                    self.assertTrue(scraper._qr_panel_visible(page))
                page.unroute(home)
                page.route(home, lambda route: route.fulfill(content_type='text/html', body='<p>loading</p>'))
                with patch.object(scraper, 'HOME', home), patch.object(scraper, 'ME_TIMEOUT_MS', 500):
                    with self.assertRaises(scraper.LoginStatusUnknown):
                        scraper.is_logged_in(page)
            finally:
                browser.close()

    def test_open_windows_update_login_without_reload(self):
        import uvicorn
        from playwright.sync_api import sync_playwright, expect

        settings.accept_notice()
        login = {'logged_in': False}
        self.stack.enter_context(patch.object(server, '_login_status', side_effect=lambda _: dict(login)))
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        srv = uvicorn.Server(uvicorn.Config(server.app, log_level='error'))
        worker = threading.Thread(target=srv.run, kwargs={'sockets': [sock]}, daemon=True)
        worker.start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(channel='chrome', headless=True)
                try:
                    url = f'http://127.0.0.1:{sock.getsockname()[1]}/'
                    gui, web = browser.new_page(), browser.new_page()
                    for page in (gui, web):
                        page.goto(url)
                        expect(page.locator('.login-card')).to_be_visible()
                    button = gui.locator('#twitterLogin button')
                    label = gui.locator('#twitterLoginText')
                    expect(label).to_have_text('未登录 X')
                    expect(button).to_be_enabled()
                    gui.route('**/api/login/twitter', lambda route: route.fulfill(
                        json={'state': 'waiting', 'message': ''}))
                    status_codes = iter([503, 200])

                    def twitter_status(route):
                        code = next(status_codes, 200)
                        route.fulfill(status=code, json={'state': 'done', 'message': '已登录 X'})

                    gui.route('**/api/login/twitter/status', twitter_status)
                    gui.locator('#twitterLogin button').click()
                    expect(gui.locator('#twitterLogin .dot.waiting')).to_be_visible()
                    expect(button).to_be_disabled()
                    expect(label).to_have_text('已登录 X', timeout=12000)
                    expect(gui.locator('#twitterLogin .dot.on')).to_be_visible()
                    expect(button).to_be_hidden()
                    twitter._save_login_state('done', '风筝书店')
                    web.bring_to_front()
                    expect(web.locator('#twitterLoginText')).to_have_text('已登录 X：风筝书店', timeout=10000)
                    twitter._save_login_state('expired')
                    expect(web.locator('#twitterLoginText')).to_have_text('X 登录已过期', timeout=10000)
                    expect(web.locator('#twitterLogin .dot.off')).to_be_visible()
                    expect(web.locator('#twitterLogin button')).to_have_text('重新登录')
                    gui.bring_to_front()
                    expect(gui.locator('.login-card')).to_be_visible()
                    expect(gui.locator('#loginText')).to_have_text('未登录小红书')
                    closed = 'X 登录窗口已关闭，请点「登录 X」重试。'
                    gui.unroute('**/api/login/twitter/status', twitter_status)
                    gui.route('**/api/login/twitter/status', lambda route: route.fulfill(
                        json={'state': 'failed', 'message': closed}))
                    gui.evaluate("""async () => {
                        document.documentElement.style.setProperty('--sidebar-width', '240px');
                        await updateTwitterLogin();
                    }""")
                    expect(gui.locator('#twitterLoginText')).to_have_attribute('title', closed)
                    xhs_button = gui.locator('#loginBtn').bounding_box()
                    x_button = gui.locator('#twitterLogin button').bounding_box()
                    for dimension in ('x', 'width', 'height'):
                        self.assertAlmostEqual(xhs_button[dimension], x_button[dimension])
                    self.assertEqual(gui.locator('#twitterLogin button').evaluate(
                        "button => getComputedStyle(button).whiteSpace"), 'nowrap')
                    gui.route('**/api/login', lambda route: route.fulfill(status=503,
                              json={'detail': '找不到登录程序'}))
                    gui.locator('.login-card [data-login]').click()
                    expect(gui.locator('#loginState')).to_contain_text('找不到登录程序')
                    login.update(logged_in=None)
                    gui.evaluate('loadStatus()')
                    expect(gui.locator('#loginText')).to_contain_text('找不到登录程序')
                    expect(gui.locator('.login-card [data-login]')).to_be_enabled()
                    login.update(logged_in=True, nickname='测试')
                    for page in (gui, web):
                        page.bring_to_front()
                        expect(page.locator('#loginText')).to_have_text('已登录：测试', timeout=10000)
                        expect(page.locator('.login-card')).to_have_count(0)
                    expect(gui.locator('#researchSource')).to_have_value('auto')
                    self.stack.enter_context(patch.object(twitter, 'cooldown_until', return_value=int(time.time()) + 600))
                    gui.evaluate("loadStatus()")
                    expect(gui.locator('#twitterCooldown')).to_be_hidden()
                    gui.locator('#researchSource').select_option('twitter')
                    expect(gui.locator('#twitterCooldown')).to_contain_text('X 暂停访问')
                    gui.locator('#researchSource').select_option('both')
                    expect(gui.locator('#twitterCooldown')).to_be_visible()
                    gui.locator('#researchSource').select_option('auto')
                    expect(gui.locator('#twitterCooldown')).to_be_hidden()
                    gui.evaluate("""() => renderThread({id:'test', messages:[
                        {role:'user', text:'研究这个问题', source:'both'},
                        {role:'assistant', parts:[{type:'twitter', status:'done', tool_id:'x-test', count:1, posts:[
                            {author:'测试作者', date:'2026-11-24', text:'<em>帖子正文</em>', url:'https://x.com/user/status/123'}
                        ]}]}
                    ]}, false)""")
                    expect(gui.locator('.msg.user .qnote')).to_have_text('调研来源 · 小红书 + X')
                    gui.locator('[data-x-posts="x-test"]').click()
                    expect(gui.locator('#sheet')).to_contain_text('<em>帖子正文</em>')
                    expect(gui.locator('#sheet em')).to_have_count(0)
                    expect(gui.locator('#sheet a')).to_have_attribute('href', 'https://x.com/user/status/123')
                finally:
                    browser.close()
        finally:
            srv.should_exit = True
            worker.join(5)
            sock.close()

    def test_incremental_updates_preserve_history_and_block_html(self):
        import uvicorn
        from playwright.sync_api import expect, sync_playwright

        settings.accept_notice()
        chat = self.chat()
        chat['messages'] = [
            {'role':'user','text':'历史问题','images':[]},
            {'role':'assistant','parts':[{'type':'text','text':'**历史回答** [来源](https://example.com)'}],
             'status':'done','draft':''},
            {'role':'user','text':'当前问题','images':[]},
            {'role':'assistant','parts':[], 'status':'running','draft':'正在回答','started':time.time()},
        ]
        agent._save(chat)
        self.stack.enter_context(patch.object(server, '_login_status', return_value={'logged_in':True, 'nickname':'测试'}))
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        port = sock.getsockname()[1]
        srv = uvicorn.Server(uvicorn.Config(server.app, log_level='error'))
        thread = threading.Thread(target=srv.run, kwargs={'sockets':[sock]}, daemon=True)
        thread.start()
        def shutdown():
            srv.should_exit = True
            thread.join(5)
            sock.close()
        self.addCleanup(shutdown)
        deadline = time.monotonic()+5
        while not srv.started and time.monotonic()<deadline:
            time.sleep(.01)
        self.assertTrue(srv.started)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            try:
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(f'http://127.0.0.1:{port}/#c=test-chat')
                page.wait_for_selector('#thread .msg:nth-child(4)')
                search = page.locator('#chatSearch')
                search.fill('历史回答 历史问题')
                page.wait_for_selector('#chats .chat-item')
                page.wait_for_timeout(300)
                self.assertEqual(page.locator('#chats .chat-item').count(), 1)
                self.assertIn('历史回答', page.locator('.chat-snippet').inner_text())
                self.assertGreater(page.locator('#chats mark.search-hit').count(), 0)
                page.locator('#chats .chat-item').click()
                page.wait_for_selector('#searchNav:not([hidden])')
                self.assertIn('1 / 2', page.locator('#searchPosition').inner_text())
                self.assertGreater(page.locator('#thread mark.search-hit').count(), 0)
                page.locator('#searchNext').click()
                self.assertIn('2 / 2', page.locator('#searchPosition').inner_text())
                page.locator('#searchPrev').click()
                self.assertIn('1 / 2', page.locator('#searchPosition').inner_text())
                # Highlighting always escapes literal HTML and regex metacharacters.
                self.assertEqual(page.evaluate("highlighted('<img src=x>', 'img')"), '&lt;<mark class="search-hit">img</mark> src=x&gt;')
                self.assertIn('search-hit', page.evaluate("highlighted('a+b', '+')"))
                # Composition must not query the partial pinyin string.
                page.evaluate("document.querySelector('#chatSearch').dispatchEvent(new CompositionEvent('compositionstart'))")
                search.fill('拼音输入中')
                page.evaluate('loadChats()')  # polling must also respect composition
                page.wait_for_timeout(300)
                self.assertEqual(page.locator('#chats .chat-item').count(), 1)
                page.evaluate("document.querySelector('#chatSearch').dispatchEvent(new CompositionEvent('compositionend'))")
                page.wait_for_selector('#chats .chat-search-state')
                search.fill('历史问题 不存在')
                page.wait_for_selector('#chats .chat-search-state')
                self.assertIn('没有找到', page.locator('#chats').inner_text())
                self.assertEqual(page.evaluate('current'), 'test-chat')
                search.press('Escape')
                page.wait_for_selector('#chats .chat-item')
                self.assertEqual(search.input_value(), '')
                handle = page.locator('#sideResize')
                handle.focus()
                handle.press('ArrowRight')
                self.assertEqual(page.locator('aside').evaluate('(el) => el.getBoundingClientRect().width'), 280)
                self.assertEqual(page.evaluate("localStorage.getItem('sidebarWidth')"), '280')
                box = handle.bounding_box()
                page.mouse.move(box['x'] + box['width'] / 2, box['y'] + 100)
                page.mouse.down()
                page.mouse.move(360, box['y'] + 100)
                page.mouse.up()
                self.assertEqual(page.locator('aside').evaluate('(el) => el.getBoundingClientRect().width'), 360)
                self.assertEqual(page.evaluate("localStorage.getItem('sidebarWidth')"), '360')
                page.screenshot(path=self.tmp / 'xhs-search-improvements.png')
                page.evaluate("window.oldNode = document.querySelector('#thread .msg'); window.oldAnswer = document.querySelectorAll('#thread .msg')[1]")
                agent.update('test-chat', lambda c,m: m.update(draft='新增文字 <img src=x onerror="window.injected=1">'))
                page.evaluate("async () => { await openChat('test-chat'); clearTimeout(pollTimer); }")
                self.assertEqual(page.locator('#thread .msg').count(), 4)
                self.assertIn('新增文字', page.locator('#thread').inner_text())
                self.assertTrue(page.evaluate("window.oldNode === document.querySelector('#thread .msg')"))
                self.assertTrue(page.evaluate("window.oldAnswer === document.querySelectorAll('#thread .msg')[1]"))
                self.assertIsNone(page.evaluate('window.injected'))
                self.assertEqual(page.locator('.md img').count(), 0)
                page.evaluate("async () => { await openChat('test-chat'); clearTimeout(pollTimer); }")
                self.assertTrue(page.evaluate("window.oldAnswer === document.querySelectorAll('#thread .msg')[1]"))
                # A network failure must retain the selected chat and its messages.
                page.route('**/api/chats/test-chat?*', lambda route: route.fulfill(status=503, body='{}', content_type='application/json'))
                page.evaluate("async () => { await openChat('test-chat'); clearTimeout(pollTimer); }")
                self.assertEqual(page.evaluate('current'), 'test-chat')
                self.assertEqual(page.locator('#thread .msg').count(), 4)
                page.set_viewport_size({'width':390,'height':844})
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 390)
                # Settings expose a concrete Codex model, optional effort, and custom IDs.
                self.stack.enter_context(patch.object(settings, 'claude_available', return_value=True))
                self.stack.enter_context(patch.object(settings, 'codex_available', return_value=True))
                self.stack.enter_context(patch.object(settings, 'claude_efforts', return_value=['low','medium','high']))
                self.stack.enter_context(patch.object(settings, 'codex_models', return_value=[
                    {'id':'test-model-a','name':'Test model','efforts':['low','high']}]))
                settings.update(lambda s: s.update(backend='codex'))
                def settings_unavailable(route):
                    route.fulfill(status=503, json={'detail':'设置服务正在启动'})
                page.route('**/api/settings', settings_unavailable)
                page.locator('#menuBtn').click()
                page.locator('#gear').click()
                page.locator('#modal [role=status]').wait_for(state='visible')
                self.assertIn('设置服务正在启动', page.locator('#modal').get_by_role('button', name='重试').evaluate(
                    '(button) => button.parentElement.textContent'))
                page.unroute('**/api/settings', settings_unavailable)
                page.locator('#modal').get_by_role('button', name='重试').click()
                page.locator('#sCodex').wait_for(state='visible')
                self.assertTrue(page.locator('#sCodex').is_visible())
                self.assertFalse(page.locator('#sClaude').is_visible())
                self.assertFalse(page.locator('#sCodexCustomField').is_visible())
                self.assertEqual(page.locator('#sCodexEffort').input_value(), '')
                page.locator('#sCodexModel').select_option('test-model-a')
                self.assertEqual(page.locator('#sCodexEffort option').count(), 3)
                page.locator('#sCodexEffort').select_option('high')
                page.locator('#sSave').click()
                page.wait_for_function("!document.querySelector('#modal').classList.contains('show')")
                self.assertEqual(settings.load()['codex_model'], 'test-model-a')
                self.assertEqual(settings.load()['codex_effort'], 'high')
                page.evaluate('openSettings()')
                self.assertEqual(page.locator('#sCodexModel').input_value(), 'test-model-a')
                self.assertEqual(page.locator('#sCodexEffort').input_value(), 'high')
                page.locator('#sCodexModel').select_option('__custom__')
                self.assertTrue(page.locator('#sCodexCustomField').is_visible())
                self.assertEqual(page.locator('#sCodexEffort').input_value(), '')
                page.locator('#sSave').click()
                self.assertIn('请填写具体模型 ID', page.locator('#sOut').inner_text())
                page.locator('#sCodexCustom').fill('test-custom-id')
                page.locator('input[name=backend][value=claude]').check()
                self.assertTrue(page.locator('#sClaude').is_visible())
                self.assertFalse(page.locator('#sCodex').is_visible())
                page.locator('#sClaudeModel').select_option('__custom__')
                page.locator('#sClaudeCustom').fill('claude-specific-id')
                page.locator('#sClaudeEffort').select_option('medium')
                page.locator('#sSave').click()
                page.wait_for_function("!document.querySelector('#modal').classList.contains('show')")
                self.assertEqual(settings.load()['claude_model'], 'claude-specific-id')
                self.assertEqual(settings.load()['claude_effort'], 'medium')
                self.assertEqual(settings.load()['codex_model'], 'test-custom-id')
                page.evaluate('openSettings()')
                page.locator('input[name=backend][value=api]').check()
                page.locator('#sKey').fill('unsaved-key-for-previous-provider')
                page.locator('#sProvider').select_option('gemini')
                self.assertEqual(page.locator('#sBase').input_value(),
                                 'https://generativelanguage.googleapis.com/v1beta/openai')
                self.assertEqual(page.locator('#sModel').input_value(), 'gemini-3.8-flash')
                self.assertEqual(page.locator('#sKey').input_value(), '')
                page.locator('#sKey').fill('fake-gemini-key')
                page.locator('#sSave').click()
                page.wait_for_function("!document.querySelector('#modal').classList.contains('show')")
                self.assertEqual(settings.load()['api']['provider'], 'gemini')
                self.assertEqual(settings.load()['api']['api_key'], 'fake-gemini-key')
                agy_radio = page.locator('input[name=backend][value=antigravity]')
                with patch.object(settings, 'find_antigravity', return_value=None):
                    page.evaluate('openSettings()')
                    expect(agy_radio).to_be_disabled()
                with patch.object(settings, 'find_antigravity', return_value='/test/agy'):
                    page.route('**/api/settings/antigravity-options?*', lambda route: route.fulfill(json={
                        'models': [{'value': 'test-flash', 'name': 'Test Flash'}],
                        'efforts': [{'value': 'low', 'name': 'Low'}] if 'test-flash' in route.request.url else [],
                    }))
                    page.evaluate('openSettings()')
                    agy_radio.check()
                    page.locator('#sAgyModel').select_option('test-flash')
                    page.locator('#sAgyEffort').select_option('low')
                    page.locator('#sSave').click()
                    page.wait_for_function("!document.querySelector('#modal').classList.contains('show')")
                    expect(page.locator('#backendLabel')).to_have_text('Antigravity CLI · test-flash')
                self.assertEqual(settings.load()['backend'], 'antigravity')
                self.assertEqual(settings.load()['antigravity_model'], 'test-flash')
                self.assertEqual(settings.load()['antigravity_effort'], 'low')
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    def test_suggestions_publish_async_avoid_repeats_and_ignore_old_requests(self):
        import uvicorn
        from playwright.sync_api import sync_playwright
        from xhs_reader import suggestions

        settings.accept_notice()
        self.stack.enter_context(patch.object(server, '_login_status', return_value={'logged_in':True}))
        starter = ['新用户可以先问些什么问题？' + str(i) for i in range(4)]
        personal = ['根据手冲预算推荐的后续问题？' + str(i) for i in range(12)]
        calls = []
        ready = False
        def batch(exclude=(), more=False):
            calls.append((list(exclude), more))
            items = [q for q in (personal if ready else starter) if q not in exclude][:4]
            return {'items':items, 'personal':ready, 'pending':not ready,
                    'revision':'generated-1' if ready else '', 'failed':False}
        self.stack.enter_context(patch.object(suggestions, 'get', side_effect=batch))
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen()
        port = sock.getsockname()[1]
        srv = uvicorn.Server(uvicorn.Config(server.app, log_level='error'))
        thread = threading.Thread(target=srv.run, kwargs={'sockets':[sock]}, daemon=True)
        thread.start()
        def shutdown():
            srv.should_exit = True
            thread.join(5)
            sock.close()
        self.addCleanup(shutdown)
        deadline = time.monotonic() + 5
        while not srv.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(srv.started)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            try:
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(f'http://127.0.0.1:{port}/')
                page.wait_for_function("document.querySelector('#examples')?.dataset.personal === 'false'")
                self.assertIn('正在根据你的聊天生成推荐', page.locator('#exNote').inner_text())
                # Poll completion: the user never needs to click to receive generated suggestions.
                ready = True
                page.evaluate('async () => { await loadExamples(false, true); clearTimeout(examplesTimer); }')
                self.assertEqual(page.locator('#examples button').all_text_contents(), personal[:4])
                self.assertIn('最近的对话', page.locator('#exNote').inner_text())
                page.locator('#exMore').click()
                page.wait_for_function("document.querySelector('#examples button')?.textContent.endsWith('4')")
                self.assertEqual(page.locator('#examples button').all_text_contents(), personal[4:8])
                self.assertTrue(calls[-1][1])
                self.assertTrue(set(starter + personal[:4]).issubset(set(calls[-1][0])))
                # An older request returning after a new welcome screen must not overwrite it.
                page.evaluate("""() => {
                    clearTimeout(examplesTimer);
                    window.originalApi = api;
                    api = (path, ...args) => path.startsWith('/api/suggestions')
                      ? new Promise(resolve => window.finishOldExamples = resolve)
                      : originalApi(path, ...args);
                    void loadExamples();
                }""")
                page.wait_for_function("typeof window.finishOldExamples === 'function'")
                page.evaluate('api = window.originalApi; newChat()')
                page.wait_for_function("document.querySelector('#examples')?.dataset.personal === 'true'")
                page.evaluate("window.finishOldExamples({items:['过期请求不能覆盖新页面'], personal:false, pending:false, revision:'old'})")
                page.wait_for_timeout(50)
                self.assertNotIn('过期请求', page.locator('#examples').inner_text())
                page.set_viewport_size({'width':390, 'height':844})
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 390)
                self.assertFalse(errors, errors)
            finally:
                browser.close()


    def test_keyboard_retry_multiwindow_sync_and_long_history(self):
        import json
        import uvicorn
        from playwright.sync_api import sync_playwright, expect

        settings.accept_notice()
        for cid, title in [('first', '第一段聊天'), ('second', '第二段聊天')]:
            self.chat(cid, title=title, messages=[{'role': 'user', 'text': title}])
        self.stack.enter_context(patch.object(server, '_login_status', return_value={'logged_in': True}))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen()
        srv = uvicorn.Server(uvicorn.Config(server.app, log_level='error'))
        thread = threading.Thread(target=srv.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        def shutdown():
            srv.should_exit = True; thread.join(5); sock.close()
        self.addCleanup(shutdown)
        deadline = time.monotonic() + 5
        while not srv.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(srv.started)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            context = browser.new_context()
            try:
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                base = f'http://127.0.0.1:{sock.getsockname()[1]}/'
                page.goto(base + '#c=first')
                page.wait_for_selector('#chats .chat-item')
                page.evaluate("window.listNode = document.querySelector('#chats .chat-item')")
                page.route('**/api/chats?*', lambda route: route.fulfill(status=503, body='{}', content_type='application/json'))
                page.evaluate('loadChats()')
                expect(page.locator('#chatListRetry')).to_be_visible()
                self.assertEqual(page.locator('#chats .chat-item').count(), 2)
                self.assertTrue(page.evaluate("window.listNode === document.querySelector('#chats .chat-item')"))
                page.unroute('**/api/chats?*')
                page.locator('#chatListRetry').click()
                expect(page.locator('#chatListStatus')).to_be_hidden()
                page.keyboard.press('Control+k')
                expect(page.locator('#chatSearch')).to_be_focused()
                page.locator('#chatSearch').fill('第一段')
                page.locator('#chatSearch').press('ArrowDown')
                expect(page.locator('[data-id="first"]')).to_be_focused()
                page.keyboard.press('Enter')
                page.wait_for_function("lastChat?.id === 'first'")
                page.keyboard.press('Escape')
                expect(page.locator('#chatSearch')).to_be_focused()
                page.locator('#chatSearch').press('Escape')
                expect(page.locator('#chats .chat-item')).to_have_count(2)

                other = context.new_page()
                other.on('pageerror', lambda e: errors.append(str(e)))
                other.goto(base + '#c=first')
                other.locator('[data-id="first"] .t').dblclick()
                other.locator('input.rename').fill('另一个窗口修改')
                other.locator('input.rename').press('Enter')
                page.bring_to_front()
                expect(page.locator('[data-id="first"] .t')).to_have_text('另一个窗口修改')
                # A server-side change from another browser is picked up on focus/poll.
                agent.organize('first', archived=True)
                page.evaluate('syncHistory()')
                expect(page.locator('[data-id="first"]')).to_have_count(0)
                agent.delete('first')
                page.evaluate('syncHistory()')
                page.wait_for_function('current === null')
                other.close()
                page.evaluate('clearTimeout(examplesTimer); clearTimeout(syncTimer); clearTimeout(pollTimer)')
                metrics = page.evaluate("""() => {
                    const chunks = Array.from({length:1500}, (_, i) => `<div class="msg"><p>历史消息 ${i} ${'较长的对话内容'.repeat(20)}</p></div>`);
                    reconcileThread(chunks);
                    const first = document.querySelector('#thread').firstElementChild;
                    const observer = new MutationObserver(() => {}); observer.observe(document.querySelector('#thread'), {childList:true});
                    const fast=[], baseline=[];
                    for (let i=0; i<5; i++) {
                        chunks[chunks.length-1] = `<div class="msg">新增回答 ${i}</div>`;
                        let start = performance.now(); reconcileThread(chunks); fast.push(performance.now()-start);
                        start = performance.now();
                        const template = document.createElement('template'); template.innerHTML = chunks.join('');
                        [...template.content.children].forEach((node, index) => {
                            const old = document.querySelector('#thread').children[index]; if (!old.isEqualNode(node)) old.replaceWith(node);
                        });
                        baseline.push(performance.now()-start);
                    }
                    const changes = observer.takeRecords(); observer.disconnect();
                    return {messages:chunks.length, fast_ms:fast.sort((a,b)=>a-b)[2], baseline_ms:baseline.sort((a,b)=>a-b)[2],
                      first_preserved:first===document.querySelector('#thread').firstElementChild, mutations:changes.length};
                }""")
                self.assertTrue(metrics['first_preserved'])
                self.assertLessEqual(metrics['mutations'], 10)
                (self.tmp / 'performance.json').write_text(json.dumps(metrics))
                self.assertFalse(errors, errors)
            finally:
                context.close(); browser.close()

    def test_drafts_recovery_and_storage_management(self):
        import base64
        import json
        import uvicorn
        from playwright.sync_api import sync_playwright, expect
        from xhs_reader import note_cache, store

        settings.accept_notice()
        png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j2ioAAAAASUVORK5CYII=')
        self.chat('first', messages=[{'role':'user','text':'原问题'}, {'role':'assistant','status':'running','draft':'保留部分答案','parts':[]}],
                  queued=[{'text':'完整未发送的问题','images':['q.png']}])
        agent.image_dir('first').mkdir()
        (agent.image_dir('first') / 'q.png').write_bytes(png)
        self.chat('second', title='第二段', messages=[])
        self.chat('created', title='新建话题', messages=[])
        agent.recover()
        self.stack.enter_context(patch.object(server, '_login_status', return_value={'logged_in':True}))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen()
        srv = uvicorn.Server(uvicorn.Config(server.app, log_level='error'))
        thread = threading.Thread(target=srv.run, kwargs={'sockets':[sock]}, daemon=True); thread.start()
        def shutdown():
            srv.should_exit = True; thread.join(5); sock.close()
        self.addCleanup(shutdown)
        deadline = time.monotonic()+5
        while not srv.started and time.monotonic()<deadline:
            time.sleep(.01)
        self.assertTrue(srv.started)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            try:
                page = browser.new_page()
                page.on('dialog', lambda dialog: dialog.accept())
                errors = []; page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}/#c=first')
                page.wait_for_function("activeDraftKey === 'first' && lastChat?.id === 'first'")
                page.locator('#input').fill('第一段草稿')
                page.locator('#file').set_input_files({'name':'draft.png','mimeType':'image/png','buffer':png})
                expect(page.locator('#thumbs .thumb')).to_have_count(1)
                page.evaluate('draftWrites')
                page.locator('[data-id="second"]').click()
                page.wait_for_function("activeDraftKey === 'second' && lastChat?.id === 'second'")
                expect(page.locator('#input')).to_have_value('')
                page.locator('#input').fill('第二段草稿')
                page.locator('[data-id="first"]').click()
                page.wait_for_function("lastChat?.id === 'first'")
                expect(page.locator('#input')).to_have_value('第一段草稿')
                expect(page.locator('#thumbs .thumb')).to_have_count(1)
                page.reload()
                page.wait_for_function("lastChat?.id === 'first'")
                expect(page.locator('#input')).to_have_value('第一段草稿')
                expect(page.locator('#thumbs .thumb')).to_have_count(1)
                expect(page.locator('#thread')).to_contain_text('保留部分答案')
                self.open_history(page)
                page.locator('#draftList .history-row').filter(has_text='测试').locator('input').check()
                with page.expect_download() as exported:
                    page.locator('#draftExport').click()
                exported_path = self.tmp / 'drafts.json'; exported.value.save_as(exported_path)
                exported_data = json.loads(exported_path.read_text(encoding='utf-8'))
                self.assertEqual(exported_data['drafts'][0]['text'], '第一段草稿')
                self.assertEqual(len(exported_data['drafts'][0]['images']), 1)
                page.locator('#sheet .close').click()
                page.locator('[data-reuse]').click()
                expect(page.locator('#input')).to_have_value('完整未发送的问题')
                expect(page.locator('#thumbs .thumb')).to_have_count(1)
                page.locator('#input').fill('')
                page.locator('[data-rm]').click()
                page.locator('[data-continue]').click()
                expect(page.locator('#input')).to_have_value('请继续回答这个问题：\n原问题')
                page.evaluate("""() => {
                    window.originalApi = api;
                    api = (path, opts={}) => path === '/api/chats' && opts.method === 'POST'
                      ? new Promise((resolve,reject) => { window.finishSend = resolve; window.failSend = () => reject(new Error('发送失败')); })
                      : originalApi(path,opts);
                }""")
                page.locator('#send').click()
                page.locator('#input').fill('发送期间的新草稿')
                page.evaluate('window.failSend()')
                expect(page.locator('#input')).to_have_value('请继续回答这个问题：\n原问题\n\n发送期间的新草稿')
                page.evaluate('draftWrites')
                page.reload()
                page.wait_for_function("lastChat?.id === 'first'")
                expect(page.locator('#input')).to_have_value('请继续回答这个问题：\n原问题\n\n发送期间的新草稿')
                page.evaluate("""() => { window.originalApi=api; api=(path,opts={}) => path==='/api/chats' && opts.method==='POST'
                  ? new Promise(resolve=>window.finishSend=resolve) : originalApi(path,opts); }""")
                page.locator('#send').click()
                page.locator('[data-id="second"]').click()
                page.wait_for_function("lastChat?.id === 'second'")
                expect(page.locator('#input')).to_have_value('第二段草稿')
                page.evaluate("window.finishSend({id:'first',queued:false})")
                page.wait_for_function('!sendInFlight')
                self.assertEqual(page.evaluate('current'), 'second')
                expect(page.locator('#input')).to_have_value('第二段草稿')
                page.locator('#newChat').click()
                page.evaluate('draftLoadPromise')
                page.locator('#input').fill('新建话题已发送')
                page.locator('#send').click()
                page.locator('#input').fill('新建话题未发出的下一问')
                page.evaluate("window.finishSend({id:'created',queued:false})")
                page.wait_for_function("lastChat?.id === 'created' && !sendInFlight")
                expect(page.locator('#input')).to_have_value('新建话题未发出的下一问')
                page.evaluate('draftWrites')
                page.reload(); page.wait_for_function("lastChat?.id === 'created'")
                expect(page.locator('#input')).to_have_value('新建话题未发出的下一问')
                agent.delete('second')
                sid = store.new_session('保留的笔记'); store.save_notes(sid,[{'id':'n','opened':True,'desc':'正文'}])
                self.open_history(page)
                page.wait_for_selector('[data-clean="trash"]')
                page.locator('[data-clean="trash"]').check()
                page.locator('#storageCleanup').click()
                expect(page.locator('#storageResult')).to_contain_text('清理完成')
                self.assertEqual(agent.list_trash(), [])
                self.assertEqual(len(note_cache.lookup_many(['n'])), 1)
                self.assertTrue(store.path(sid).exists())
                self.assertTrue(agent._path('first').exists())
                page.locator('#draftList .history-row').filter(has_text='新建话题').locator('input').check()
                page.locator('#draftDelete').click()
                expect(page.locator('#draftList')).not_to_contain_text('新建话题')
                expect(page.locator('#input')).to_have_value('')
                self.assertTrue(agent._path('created').exists())
                page.evaluate("recordFailure('GET /api/test?token=private-query','Authorization: Bearer private-auth\\npassword=private-password')")
                page.locator('#openDiagnostics').click()
                expect(page.locator('#diagnosticCopy')).to_be_enabled()
                report = page.locator('#diagnosticReport').inner_text()
                for secret in ('private-query','private-auth','private-password'):
                    self.assertNotIn(secret,report)
                page.evaluate("copyText = async text => { window.copiedDiagnostic=text; return true; }")
                page.locator('#diagnosticCopy').click()
                expect(page.locator('#diagnosticResult')).to_have_text('已复制')
                self.assertEqual(page.evaluate('window.copiedDiagnostic'),report)
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    def test_history_management_backup_filters_and_progress(self):
        import uvicorn
        from playwright.sync_api import sync_playwright, expect

        settings.accept_notice()
        self.chat(title='黄启亮证件', updated='2026-11-13 10:00', messages=[
            {'role': 'user', 'text': '身份证怎么办？'},
            {'role': 'assistant', 'status': 'done', 'parts': [{'type': 'text', 'text': '黄启亮请准备材料'}]},
        ])
        self.chat('other', title='另一个对话', updated='2026-10-01 10:00', messages=[])
        self.stack.enter_context(patch.object(server, '_login_status', return_value={'logged_in': True}))
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen()
        srv = uvicorn.Server(uvicorn.Config(server.app, log_level='error'))
        thread = threading.Thread(target=srv.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        def shutdown():
            srv.should_exit = True; thread.join(5); sock.close()
        self.addCleanup(shutdown)
        deadline = time.monotonic() + 5
        while not srv.started and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(srv.started)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            try:
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}/#c=test-chat')
                page.wait_for_selector('[data-id="test-chat"]')
                self.assertEqual(page.locator('aside #chatSearchHint, aside .history-controls, aside .history-filters, aside #historyManage').count(), 0)
                row = page.locator('[data-id="test-chat"]')
                star = row.locator('[data-pin]')
                row.hover()
                star.click()
                expect(star).to_have_attribute('aria-pressed', 'true')
                expect(page.locator('#chats .chat-item').first).to_have_attribute('data-id', 'test-chat')
                self.assertEqual(page.evaluate('current'), 'test-chat')
                page.reload()
                expect(star).to_have_text('★')
                star.click()
                expect(star).to_have_attribute('aria-pressed', 'false')
                expect(page.locator('#chats .chat-item').first).to_have_attribute('data-id', 'other')
                row.hover()
                page.locator('[data-organize="test-chat"]').click()
                page.locator('#togglePin').click()
                expect(page.locator('#chats .chat-item').first).to_have_attribute('data-id', 'test-chat')
                self.assertTrue(agent.load('test-chat')['pinned'])
                page.locator('[data-id="test-chat"]').hover()
                page.locator('[data-organize="test-chat"]').click()
                page.locator('#toggleArchive').click()
                expect(page.locator('[data-id="test-chat"]')).to_have_count(0)
                self.open_history(page)
                page.locator('#chatView').select_option('archived')
                page.wait_for_selector('[data-id="test-chat"]')
                page.locator('#sheet .close').click()
                page.locator('#chatSearch').fill('身份证 黄启亮')
                page.wait_for_timeout(300)
                self.open_history(page)
                page.locator('.history-filters summary').click()
                page.locator('#chatScope').select_option('user')
                expect(page.locator('#chats .chat-item')).to_have_count(0)
                page.locator('#chatScope').select_option('all')
                page.wait_for_selector('[data-id="test-chat"]')
                page.locator('#chatSince').fill('2026-11-14')
                page.locator('#chatSince').dispatch_event('change')
                expect(page.locator('#chats .chat-item')).to_have_count(0)
                page.locator('#resetFilters').click()
                page.locator('#chatView').select_option('all')
                page.locator('#sheet .close').click()
                page.locator('#chatSearch').fill('')
                page.wait_for_selector('[data-id="test-chat"]')
                self.open_history(page)
                response = page.request.post(f'http://127.0.0.1:{sock.getsockname()[1]}/api/backup/export', headers={'Origin': 'https://other.example'})
                self.assertEqual(response.status, 403)
                with page.expect_download() as download:
                    page.locator('#backupExport').click()
                archive = self.tmp / 'ui-backup.zip'
                download.value.save_as(archive)
                expect(page.locator('#backupResult')).to_have_text('备份已下载')
                page.locator('#sheet .close').click()
                page.locator('[data-del="test-chat"]').click(force=True)
                expect(page.locator('[data-id="test-chat"]')).to_have_count(0)
                page.locator('#historyUndo').click()
                page.wait_for_selector('[data-id="test-chat"]')
                page.locator('[data-del="test-chat"]').click(force=True)
                self.open_history(page)
                page.locator('[data-restore="test-chat"]').click()
                page.wait_for_selector('[data-id="test-chat"]')
                page.locator('#sheet .close').click()
                page.locator('[data-del="test-chat"]').click(force=True)
                self.open_history(page)
                page.locator('[data-purge="test-chat"]').click()
                expect(page.locator('[data-purge="test-chat"]')).to_have_count(0)
                page.locator('#backupFile').set_input_files(archive)
                expect(page.locator('#backupPreview')).to_contain_text('预计新增 1 个对话')
                self.assertFalse(agent._path('test-chat').exists())
                page.locator('#backupCancel').click()
                self.assertFalse(agent._path('test-chat').exists())
                page.locator('#backupFile').set_input_files(archive)
                page.locator('#backupConfirm').click()
                expect(page.locator('#backupResult')).to_contain_text('已导入 1 个对话')
                expect(page.locator('#backupResult')).to_contain_text('跳过 1 个已有对话')
                page.wait_for_selector('[data-id="test-chat"]')
                page.screenshot(path=self.tmp / 'xhs-history-management.png')
                page.locator('#sheet .close').click()
                page.locator('[data-id="test-chat"]').click()
                page.wait_for_function("lastChat?.id === 'test-chat'")
                page.evaluate("""() => {
                    clearTimeout(pollTimer); lastChat.running = true;
                    const m = lastChat.messages.at(-1);
                    m.status = 'running'; m.started = Date.now()/1000-65; m.last_activity = Date.now()/1000-40;
                    updateTaskProgress();
                }""")
                expect(page.locator('#taskStage')).to_have_text('等待模型返回')
                expect(page.locator('#taskElapsed')).to_contain_text('没有新内容')
                page.evaluate("lastChat.messages.at(-1).parts.push({type:'read',status:'running'}); updateTaskProgress()")
                expect(page.locator('#taskStage')).to_have_text('正在阅读笔记')
                page.evaluate("lastChat.messages.at(-1).parts.pop(); lastChat.messages.at(-1).draft='回答'; updateTaskProgress()")
                expect(page.locator('#taskStage')).to_have_text('正在生成回答')
                self.assertIn('&lt;img', page.evaluate("renderStep({type:'search',status:'done',count:'<img src=x onerror=alert(1)>',session:'x'})"))
                self.assertEqual(page.evaluate("safeHref('javascript:alert(1)')"), '#')
                page.set_viewport_size({'width': 390, 'height': 844})
                page.locator('#menuBtn').click()
                page.wait_for_function("Math.abs(document.querySelector('aside').getBoundingClientRect().left) < 1")
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 390)
                page.screenshot(path=self.tmp / 'xhs-history-mobile.png')
                self.assertFalse(errors, errors)
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
