const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require('playwright');
const executablePath = process.env.CHROMIUM_PATH || chromium.executablePath();
if (!fs.existsSync(executablePath)) process.exit(77);
const config = {
  models:{active:'a',presets:[{id:'a',name:'主模型',model:'demo',base_url:'https://model.test/v1',
    temperature:0,timeout_seconds:60,keyConfigured:true}]},
  agent:{system_prompt:'初始提示词'},
  harness:{prompt_sections:[],plugin_modules:['demo.py'],disabled_modules:[],enabled_plugins:[]},
  skills:{directories:[],inline:[]},
  tools:{mcp_servers:[{name:'remote',url:'https://service.test/mcp',command:'',transport:'sse',
    enabled:true,namespace_tools:true,lazy_tools:false,call_timeout_seconds:60,
    args:[],headerKeys:['Authorization'],envKeys:[],argsConfigured:false}]}
};
const runtime = {model:'demo',tools:['echo'],mcp:['remote'],plugins:[],skills:[]};
const task = {id:'job',userId:'u',conversationId:'c',kind:'WATCH',state:'NEEDS_HUMAN',
  stateVersion:7,progress:60,retryCount:3,lastError:'<img src=x onerror=alert(1)>',
  evidence:['证据'],proofChain:[],wakeupState:'PENDING',intervention:null,actions:['resume']};

// 每个场景由 pytest 启动独立进程。仅从静态目录和内存提供响应，绝不放行请求。
const origin = 'https://agent.test';
const scenario = process.argv[2];
const mobile = {width:375, height:812};
const sections = {模型:'models', 提示词:'prompts', 技能:'skills', MCP:'mcp', 插件:'plugins'};
const history = {session_id:'original', title:'已有会话', usage:{total_tokens:3}};
const errors = [], writes = [], chats = [], previews = [], previewReplies = [];
let page, reads = 0, guideLoads = 0;
const click = name => page.getByRole('button', {name, exact:true}).click();
const field = name => page.getByLabel(name, {exact:true});
const fits = async name => assert.equal(
  await page.evaluate(() => document.documentElement.scrollWidth), mobile.width, name);
const event = (type, data) => `event: ${type}\r\ndata: ${JSON.stringify(data)}\r\n\r\n`;

async function serve(route) {
  const req = route.request(), url = new URL(req.url()), path = url.pathname;
  assert.equal(url.origin, origin);
  assert.equal(url.search, '');
  if (path.startsWith('/api/admin/')) {
    assert.equal(req.headers().authorization, 'Bearer test-only');
    // 预览是鉴权的只读 POST，不能计作配置提交。
    if (path === '/api/admin/skills/preview') {
      assert.equal(req.method(), 'POST');
      assert.equal(req.headers()['content-type'], 'application/json');
      assert.equal((await req.allHeaders()).cookie, undefined);
      previews.push(req.postDataJSON());
      const reply = previewReplies.shift();
      assert.ok(reply, '意外的预览请求');
      return route.fulfill(reply);
    }
    let data = {revision:'12345678', config, runtime};
    if (req.method() === 'GET') reads++;
    else writes.push(req.postDataJSON());
    if (path === '/api/admin/tasks') data = [task];
    else if (path === '/api/admin/tasks/job/intervention') data = task;
    else {
      assert.equal(path, '/api/admin/config');
      assert.ok(['GET', 'PATCH'].includes(req.method()));
      if (req.method() === 'PATCH') {
        if (writes.at(-1).changes.models.presets[0].api_key === null) {
          return route.fulfill({status:422, json:{code:'INVALID_CONFIG', message:'模型密钥为必填项'}});
        }
        if (scenario === 'invalidUpload') {
          return route.fulfill({status:409, json:{code:'REVISION_CONFLICT', message:'版本冲突', data:{}}});
        }
        if (writes.length === 1 && scenario === 'settings') {
          return route.fulfill({status:409, json:{code:'RUNTIME_BUSY', message:'运行繁忙'}});
        }
        const saved = structuredClone(writes.at(-1).changes);
        const preset = saved.models.presets[0];
        if (preset.api_key !== undefined) {
          preset.keyReference = /^\$\{[A-Za-z_][A-Za-z0-9_]*\}$/.test(preset.api_key) ? preset.api_key : undefined;
        }
        delete preset.api_key;
        for (const server of saved.tools.mcp_servers) delete server.headers;
        const skills = saved.skills.inline.filter(item => item.enabled).map(item => ({
          name:item.name, description:item.description, source:'inline',
          user_invocable:item.user_invocable, disable_model_invocation:item.disable_model_invocation,
        }));
        data = {revision:'abcdef01', config:saved, runtime:{...runtime, model:'demo-v2', skills}};
      }
    }
    return route.fulfill({json:{code:'OK', message:'成功', data}});
  }
  assert.equal(req.headers().authorization, undefined);
  if (path === '/') return route.fulfill({path:'index.html'});
  if (path === '/admin') return route.fulfill({path:'admin.html'});
  if (path === '/static/plugin-guide.html') {
    guideLoads++;
    return route.fulfill({contentType:'text/html', body:'<pre><code id="greet-source">greet.py</code></pre>'});
  }
  if (path.startsWith('/static/')) return route.fulfill({path:path.slice(8)});
  if (path === '/api/sessions') return route.fulfill({json:[history]});
  if (path.startsWith('/api/sessions/')) {
    const messages = path.endsWith('/original') ? [{role:'user', content:'历史正文'}] : [];
    return route.fulfill({json:{messages, usage:history.usage}});
  }
  assert.equal(path, '/api/chat/stream');
  assert.equal(req.method(), 'POST');
  const body = req.postDataJSON();
  chats.push(body);
  const admin = new URL(page.url()).pathname === '/admin';
  if (admin) {
    assert.equal(req.headers().referer, undefined);
    assert.equal((await req.allHeaders()).cookie, undefined);
    assert.doesNotMatch(JSON.stringify(req.headers()), /test-only|draft-key|草稿正文/);
  }
  const content = admin ? task.lastError : '**首页回答**';
  const reply = event('assistant_delta', {content:'部分'}) + event('assistant_completed', {content})
    + event('done', {content, session_usage:{total_tokens:7}}).trimEnd();
  return route.fulfill({contentType:'text/event-stream', body:body.message === '失败'
    ? event('error', {message:'private-error'}) : reply});
}

async function login(key) {
  await page.locator('#token').fill('test-only');
  await click('进入管理台');
  await page.locator(`nav [data-page="${key}"][aria-current="page"]`).waitFor();
  assert.equal(await page.locator('#token').inputValue(), '');
}

async function home() {
  await page.goto(origin);
  await page.locator('#session-total-tokens').filter({hasText:/^3$/}).waitFor();
  const input = page.locator('#message-input');
  const id = await page.evaluate(() => localStorage.getItem('react-agent-session'));
  await input.fill('首页问题');
  await click('使用 Agent');
  assert.ok(await input.evaluate(el => document.activeElement === el));
  assert.equal(await input.inputValue(), '首页问题');
  await input.press('Enter');
  await page.getByText('首页回答', {exact:true}).waitFor();
  await page.locator('#send-button:enabled').waitFor();
  assert.equal(await page.locator('#session-total-tokens').textContent(), '7');
  assert.deepEqual(chats, [{session_id:id, message:'首页问题'}]);

  // 旧请求在切换会话后才返回时，事件必须被请求代际和 session_id
  // 双重隔离，不能写入新会话的消息区，也不能清理新请求的状态。
  await page.evaluate(() => {
    const previousFetch = window.fetch;
    window.fetch = (url, options) => {
      const body = JSON.parse(options?.body || '{}');
      if (body.message !== '旧会话请求') return previousFetch(url, options);
      window.resolveOldSession = () => {};
      return new Promise(resolve => {
        window.resolveOldSession = () => resolve(new Response(
          'event: assistant_delta\r\ndata: ' + JSON.stringify({
            content: '旧会话答案', session_id: body.session_id,
          }) + '\r\n\r\n' +
          'event: assistant_completed\r\ndata: ' + JSON.stringify({
            content: '旧会话答案', session_id: body.session_id,
          }) + '\r\n\r\n' +
          'event: done\r\ndata: ' + JSON.stringify({
            content: '旧会话答案', session_id: body.session_id,
          }) + '\r\n\r\n',
          {headers:{'Content-Type':'text/event-stream'}},
        ));
      });
    };
  });
  await input.fill('旧会话请求');
  await click('发送');
  await page.waitForFunction(() => typeof window.resolveOldSession === 'function');
  await click('新会话');
  await input.fill('新会话请求');
  await click('发送');
  await page.getByText('首页回答', {exact:true}).waitFor();
  await page.evaluate(() => window.resolveOldSession());
  await page.waitForTimeout(50);
  assert.doesNotMatch(await page.locator('#messages').textContent(), /旧会话答案/);

  await page.setViewportSize(mobile);
  const list = page.locator('#session-list');
  assert.ok(await list.isHidden());
  await click('历史会话');
  assert.equal(await page.locator('#session-toggle').getAttribute('aria-expanded'), 'true');
  await list.getByText(history.title).click();
  await page.locator('#messages').getByText('历史正文').waitFor();
  assert.ok(await list.isHidden());
  await fits('首页');
  for (const [name, key] of Object.entries(sections)) {
    const link = page.getByRole('link', {name, exact:true});
    assert.equal(await link.getAttribute('href'), `/admin#${key}`);
    const before = reads;
    await link.click();
    await page.locator('#token').waitFor();
    assert.equal(reads, before, '登录前不能读取管理配置');
    await login(key);
    await fits(name);
    await page.getByRole('link', {name:'返回聊天'}).click();
    await page.locator('#messages').getByText('历史正文').waitFor();
  }
  assert.deepEqual(writes, []);
}

async function settings() {
  config.models.presets[0].keyReference = '${MODEL_KEY}';
  await page.goto(`${origin}/admin#unknown`);
  await login('models');
  await field('模型名称').fill('demo-v2');
  await click('提示词');
  await field('系统提示词').fill('新提示词');
  await click('技能');
  await field('项目内技能目录').fill('./examples/skills\n');
  await click('MCP');
  assert.equal(await field('请求头值').getAttribute('type'), 'password');
  assert.equal(await field('请求头值').inputValue(), '');
  await field('按需加载').check();
  await click('插件');
  await click('全部停用');
  await click('保存并应用');
  await click('取消');
  assert.deepEqual(writes, []);
  await click('保存并应用');
  await click('确认应用');
  await page.getByText(/运行繁忙/).first().waitFor();
  const changes = {
    models:{active:'a', presets:[{...config.models.presets[0], model:'demo-v2'}]},
    agent:{system_prompt:'新提示词'}, skills:{directories:['./examples/skills'], inline:[]},
    harness:{...config.harness, disabled_modules:['demo.py']},
    tools:{mcp_servers:[{...config.tools.mcp_servers[0], lazy_tools:true}]},
  };
  assert.deepEqual(writes, [{baseRevision:'12345678', confirm:true, changes}]);
  await click('提示词');
  assert.equal(await field('系统提示词').inputValue(), '新提示词');
  await click('使用 Agent');
  assert.equal(await page.locator('#agent-model').textContent(), 'demo');
  assert.ok(await page.locator('#agent-draft').isVisible());
  await click('保存并应用');
  await click('确认应用');
  await page.locator('#save:disabled').waitFor();
  assert.deepEqual(writes[1], writes[0]);
  assert.equal(await page.locator('#agent-model').textContent(), 'demo-v2');
  assert.ok(await page.locator('#agent-draft').isHidden());
  await page.setViewportSize(mobile);
  await click('长任务');
  await click('恢复监听');
  await fits('长任务');
  await page.locator('#reason').fill('已修复');
  await click('确认恢复监听');
  await page.getByText(/处置已提交/).waitFor();
  assert.deepEqual(writes[2], {action:'resume', reason:'已修复', confirm:true,
    expectedStateVersion:7, userId:'u', conversationId:'c'});
  assert.equal(await page.locator('img').count(), 0);
  assert.deepEqual(await page.evaluate(() => [localStorage.length, sessionStorage.length]), [0, 0]);
}

async function keys() {
  config.models.presets[0].keyReference = '${MODEL_KEY}';
  await page.goto(`${origin}/admin#models`);
  await login('models');
  const key = field('API 密钥');
  assert.equal(await key.inputValue(), '${MODEL_KEY}');
  assert.equal(await key.getAttribute('type'), 'text');
  for (const [label, replacement] of [['预设 ID', 'other'], ['服务地址', 'https://other.test']]) {
    const input = field(label), original = await input.inputValue();
    await input.fill(replacement);
    await click('保存并应用');
    assert.match(await page.locator('#notice').textContent(), /重填密钥/);
    assert.equal(await key.getAttribute('aria-invalid'), 'true');
    await input.fill(original);
  }
  assert.deepEqual(writes, []);

  await field('清除密钥').click();
  assert.ok(await key.isDisabled());
  await click('保存并应用');
  await click('确认应用');
  await page.getByText(/模型密钥为必填项/).waitFor();
  assert.equal(writes[0].changes.models.presets[0].api_key, null);
  await field('清除密钥').click();
  assert.equal(await key.inputValue(), '${MODEL_KEY}');

  for (const value of ['private-key', '${9KEY}', '${BAD-KEY}', 'prefix${KEY}', '${KEY} ']) {
    await key.fill(value);
    assert.equal(await key.getAttribute('type'), 'password', value);
  }
  await key.fill('${_Model2}');
  assert.equal(await key.getAttribute('type'), 'text');
  await click('保存并应用');
  await click('确认应用');
  await page.locator('#save:disabled').waitFor();
  assert.equal(writes[1].changes.models.presets[0].api_key, '${_Model2}');
  assert.equal(await key.inputValue(), '${_Model2}');
  assert.equal(await key.getAttribute('type'), 'text');
}

async function guide() {
  const url = `${origin}/admin#plugins`;
  await page.goto(url);
  await login('plugins');
  const toggle = page.getByRole('button', {name:'插件开发文档'});
  const frame = page.locator('iframe[title="插件开发文档"]');
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(guideLoads, 0);
  await toggle.press('Enter');
  await frame.contentFrame().locator('#greet-source').waitFor();
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
  const link = page.getByRole('link', {name:/新标签页/});
  assert.equal(await link.getAttribute('href'), '/static/plugin-guide.html');
  assert.equal(await link.getAttribute('target'), '_blank');
  await toggle.press('Space');
  assert.ok(await frame.isHidden());
  assert.ok(await page.locator('#save').isDisabled());
  await field('插件名筛选').fill('welcome');
  await page.setViewportSize(mobile);
  await toggle.click();
  await frame.waitFor();
  await fits('插件开发文档');
  await toggle.click();
  assert.equal(await field('插件名筛选').inputValue(), 'welcome');
  assert.ok(await page.locator('#save').isEnabled());
  assert.equal(page.url(), url);
  assert.equal(guideLoads, 1);
  assert.equal(reads, 1);
  assert.deepEqual(writes, []);
}

const file = (name, content) => ({name, mimeType:'application/octet-stream', buffer:Buffer.from(content)});
const preview = data => ({json:{code:'OK', message:'操作成功', requestId:'req_01', data}});
const brief = {name:'brief', description:'', keywords:[], body:'提炼三点。',
  enabled:true, user_invocable:true, disable_model_invocation:false};

async function upload() {
  await page.setViewportSize(mobile);
  await page.goto(`${origin}/admin#skills`);
  await login('skills');
  await page.context().addCookies([{url:origin, name:'test', value:'private-cookie'}]);
  const picker = page.locator('input[type=file]');
  const [chooser] = await Promise.all([page.waitForEvent('filechooser'), click('上传技能')]);
  assert.ok(!chooser.isMultiple());
  assert.equal(await picker.getAttribute('accept'), '.md,.zip');
  assert.match(await page.locator('#heading + p').textContent(), /UTF-8.*256 KiB.*ZIP.*本机预览/);
  await chooser.setFiles([]);
  assert.ok(await page.locator('#save').isDisabled());
  assert.deepEqual(previews, []);

  await click('MCP');
  await field('请求头值').fill('draft-key');
  await click('技能');
  await field('项目内技能目录').fill('./skills');
  const body = '  提炼三点。\r\n</textarea><script>alert(1)</script><img src=x>\r\n';
  const content = '\uFEFF---\r\nname: brief\r\ndescription: 摘要\r\nkeywords: [提炼, 总结]\r\n'
    + 'user-invocable: true\r\ndisable-model-invocation: true\r\ntools: [echo]\r\n---\r\n' + body;
  const imported = {...brief, description:'摘要', keywords:['提炼','总结'], body, disable_model_invocation:true};
  previewReplies.push(preview(imported));
  await picker.setInputFiles(file('SKILL.md', content));
  await field('技能名称').waitFor();
  assert.deepEqual(previews, [{filename:'SKILL.md', content}]);
  assert.equal(await field('技能名称').inputValue(), 'brief');
  assert.ok(await field('技能名称').evaluate(el => el === document.activeElement));
  assert.equal(await field('关键词').inputValue(), '提炼，总结');
  assert.equal(await field('摘要').inputValue(), '摘要');
  assert.equal(await field('技能正文').inputValue(), body.replaceAll('\r\n', '\n'));
  assert.equal(await page.locator('#page script, #page img').count(), 0);
  for (const label of ['启用', '允许用户 /名称 调用', '禁止模型调用']) assert.ok(await field(label).isChecked());
  await page.getByText(/来源.*正文.*启用.*用户.*模型/).waitFor();
  await page.getByText('尚未加载技能').waitFor();
  await fits('技能草稿');
  await field('摘要').fill('已审核');
  await click('MCP');
  assert.equal(await field('请求头值').inputValue(), 'draft-key');
  await click('技能');
  assert.equal(await field('摘要').inputValue(), '已审核');
  await click('保存并应用');
  await click('取消');
  assert.deepEqual(writes, []);
  await click('保存并应用');
  await click('确认应用');
  await page.locator('#save:disabled').waitFor();
  await page.getByText('文本技能', {exact:true}).waitFor();
  assert.equal(await page.locator('.skill-review').count(), 0);
  const changes = structuredClone(config);
  changes.skills = {directories:['./skills'], inline:[{...imported, description:'已审核'}]};
  changes.tools.mcp_servers[0].headers = {Authorization:'draft-key'};
  assert.deepEqual(writes, [{baseRevision:'12345678', changes, confirm:true}]);
  assert.equal(await field('摘要').inputValue(), '已审核');
  assert.equal(await page.locator('#revision').textContent(), 'abcdef01');
}

async function invalidUpload() {
  await page.goto(`${origin}/admin#skills`);
  await login('skills');
  const picker = page.locator('input[type=file]');
  const error = page.locator('#notice.error');
  // 模拟选择器通常禁止的输入，不从本机读取目录或文件。
  for (const [kind, message] of [['multiple', /一个/], ['directory', /目录/], ['unreadable', /读取/]]) {
    await picker.evaluate((input, kind) => {
      const files = new DataTransfer();
      const first = new File(['内容'], 'brief.md');
      if (kind === 'directory') Object.defineProperty(first, 'webkitRelativePath', {value:'dir/brief.md'});
      if (kind === 'unreadable') first.arrayBuffer = async () => { throw new Error('private-error'); };
      files.items.add(first);
      if (kind === 'multiple') files.items.add(new File(['内容'], 'more.md'));
      input.files = files.files;
      input.dispatchEvent(new Event('change'));
    }, kind);
    await error.filter({hasText:message}).waitFor();
    assert.doesNotMatch(await error.textContent(), /private-error/);
  }
  for (const [sample, message] of [
    [file('script.py', 'test'), /\.md/],
    [file('large.md', Buffer.alloc(262145)), /256 KiB/],
    [file('binary.md', [0xc3, 0x28]), /UTF-8/],
  ]) {
    await picker.setInputFiles(sample);
    await error.filter({hasText:message}).waitFor();
    assert.equal(await picker.inputValue(), '');
  }
  assert.deepEqual(previews, []);
  assert.ok(await page.locator('#save').isDisabled());
  const sample = file('brief.md', brief.body);
  const other = `---\nname: brief\nenabled: false\nuser-invocable: false\n---\n${brief.body}`;
  previewReplies.push(preview(brief), {status:409, json:{code:'RUNTIME_BUSY', message:'稍后再试', data:{}}},
    preview(brief), preview({...brief, enabled:false, user_invocable:false}));
  await picker.setInputFiles(sample);
  await field('技能名称').waitFor();
  await field('技能正文').fill('保留修改');
  await picker.setInputFiles(sample);
  await error.filter({hasText:'稍后再试'}).waitFor();
  assert.equal(await picker.inputValue(), '');
  assert.equal(await field('技能正文').inputValue(), '保留修改');
  await picker.setInputFiles(sample);
  await field('技能名称').nth(1).waitFor();
  assert.deepEqual(previews, Array(3).fill({filename:'brief.md', content:brief.body}));
  assert.equal(await field('技能名称').first().inputValue(), 'brief');
  await click('保存并应用');
  await error.filter({hasText:'不能重复'}).waitFor();
  await field('技能名称').nth(1).fill('renamed');
  await page.getByRole('button', {name:'删除', exact:true}).nth(1).click();
  await click('确认删除');
  assert.equal(await field('技能正文').inputValue(), '保留修改');
  await picker.setInputFiles(file('SKILL.md', other));
  await field('技能名称').nth(1).waitFor();
  assert.ok(!await field('启用').nth(1).isChecked());
  assert.ok(!await field('允许用户 /名称 调用').nth(1).isChecked());
  await field('技能名称').nth(1).fill('renamed');

  const limit = '\uFEFF' + 'a'.repeat(262144 - 3);
  previewReplies.push(preview({...brief, name:'', body:limit.slice(1)}));
  await picker.setInputFiles(file('SKILL.MD', limit));
  await field('技能名称').nth(2).waitFor();
  assert.equal(previews.at(-1).content, limit);
  assert.equal(await field('技能名称').nth(2).inputValue(), '');
  await field('技能名称').nth(2).fill('manual');
  assert.deepEqual(writes, []);
  await click('保存并应用');
  await click('确认应用');
  await error.filter({hasText:/版本冲突/}).waitFor();
  assert.equal(writes.length, 1);
  assert.equal(await page.locator('#revision').textContent(), '12345678');
  assert.equal(await field('技能正文').first().inputValue(), '保留修改');
  assert.equal(await field('技能名称').nth(2).inputValue(), 'manual');
  await page.getByText('尚未加载技能').waitFor();
}

async function chat() {
  await page.setViewportSize(mobile);
  await page.goto(`${origin}/admin#prompts`);
  await page.evaluate(() => { localStorage.setItem('react-agent-session', 'original'); });
  await page.context().addCookies([{url:origin, name:'test', value:'private-cookie'}]);
  await login('prompts');
  await field('系统提示词').fill('草稿正文');
  await click('模型');
  assert.equal(await field('API 密钥').getAttribute('type'), 'password');
  assert.equal(await field('API 密钥').inputValue(), '');
  await field('API 密钥').fill('draft-key');
  await click('使用 Agent');
  const input = page.locator('#agent-input'), log = page.getByRole('log');
  await input.fill('<b>问题</b>');
  await input.press('Shift+Enter');
  assert.equal(await input.inputValue(), '<b>问题</b>\n');
  await input.press('Enter');
  await log.getByText(task.lastError, {exact:true}).waitFor();
  assert.equal(await log.locator('img').count(), 0);
  await log.getByText('<b>问题</b>', {exact:true}).waitFor();
  await fits('使用 Agent');
  await input.fill('失败');
  await click('提示词');
  assert.equal(await field('系统提示词').inputValue(), '草稿正文');
  await click('使用 Agent');
  assert.equal(await input.inputValue(), '失败');
  await log.getByText(task.lastError, {exact:true}).waitFor();
  await click('发送');
  await log.getByText(/回复失败/).waitFor();
  assert.doesNotMatch(await log.textContent(), /private-error/);
  const id = chats[0].session_id;
  assert.match(id, /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  assert.deepEqual(chats, [{session_id:id, message:'<b>问题</b>'}, {session_id:id, message:'失败'}]);
  assert.deepEqual(writes, []);

  // route.fulfill 会缓冲整个响应；用可控字节流验证增量显示、停止和退出时的中止信号。
  await page.evaluate(frame => {
    const fetch = window.fetch;
    window.fetch = (url, options) => {
      if (JSON.parse(options?.body || '{}').message !== '等待') return fetch(url, options);
      window.pending = options.signal;
      const bytes = new TextEncoder().encode(frame);
      return new Response(new ReadableStream({start(controller) {
        for (const byte of bytes) controller.enqueue(Uint8Array.of(byte));
      }}), {headers:{'Content-Type':'text/event-stream'}});
    };
  }, event('assistant_delta', {content:'增量回复'}));
  async function interrupt(action) {
    await input.fill('等待');
    await click('发送');
    await log.getByText('增量回复', {exact:true}).waitFor();
    await click(action);
    if (action === '退出管理台') await click('放弃并退出');
    assert.ok(await page.evaluate(() => window.pending.aborted));
  }
  await interrupt('停止');
  await log.getByText('已停止').waitFor();
  await click('新会话');
  assert.ok(await page.locator('#agent-welcome').isVisible());
  assert.doesNotMatch(await log.textContent(), /增量回复|问题/);
  await input.fill('下一轮');
  await click('发送');
  await log.getByText(task.lastError, {exact:true}).waitFor();
  assert.ok(chats[2].session_id && chats[2].session_id !== id);
  await interrupt('退出管理台');
  await login('agent');
  assert.equal(await input.inputValue(), '');
  assert.doesNotMatch(await log.textContent(), /下一轮|增量回复/);
  assert.ok(await page.locator('#agent-draft').isHidden());
  assert.deepEqual(await page.evaluate(() => [{...localStorage}, sessionStorage.length]),
    [{'react-agent-session':'original'}, 0]);

}

(async () => {
  const browser = await chromium.launch({executablePath});
  try {
    page = await browser.newPage({serviceWorkers:'block'});
    page.setDefaultTimeout(5000);
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', serve);
    await ({home, settings, keys, chat, guide, upload, invalidUpload})[scenario]();
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exit(1); });
