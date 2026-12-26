/**
 * VersTTS 公共 JavaScript 库
 * 包含所有模型页面共享的函数和工具
 */

// 任务归属标识：内网部署，每人分配固定 IP，后端直接用 client IP 标记任务归属。
// 无需前端注入任何标识头 —— IP 绑定人，换浏览器/设备/清缓存都不影响归属，
// 比绑定浏览器 localStorage 的 uid 更稳定。

const VersTTS = {
    // API 基础 URL
    API_BASE: window.location.origin,

    // ==================== 鉴权（CAS 代理验密码签发的 JWT）====================
    // token 存 localStorage，所有受保护 API 经 apiFetch 自动带 Authorization 头；
    // <audio>/SSE 等无法设头的场景，把 token 作为 ?token= 拼进 URL。
    TOKEN_KEY: 'versTTS_token',

    getToken() {
        return localStorage.getItem(this.TOKEN_KEY);
    },
    setToken(token) {
        localStorage.setItem(this.TOKEN_KEY, token);
    },
    clearToken() {
        localStorage.removeItem(this.TOKEN_KEY);
        // 兼容清理旧的假登录标记
        localStorage.removeItem('versTTS_auth');
        localStorage.removeItem('versTTS_username');
    },
    /** 鉴权请求头（无 token 返回空对象，避免污染请求） */
    authHeaders() {
        const t = this.getToken();
        return t ? { 'Authorization': 'Bearer ' + t } : {};
    },

    /**
     * 统一带鉴权的 fetch 封装。
     * - 自动合并 Authorization 头；FormData 请求不设 Content-Type（交由浏览器带 boundary）。
     * - 401：清 token 并踢回登录页（不在各调用处单独跳转，避免轮询误退）。
     * - 返回 Response 对象；调用方按需 .json()/.text()。
     */
    async apiFetch(path, opts = {}) {
        const headers = { ...(opts.headers || {}), ...this.authHeaders() };
        if (opts.body instanceof FormData) {
            // FormData 不设 Content-Type，浏览器自动加 multipart boundary
        } else if (opts.body && !headers['Content-Type'] && !(opts.body instanceof URLSearchParams)) {
            headers['Content-Type'] = 'application/json';
        }
        const resp = await fetch(path, { ...opts, headers });
        if (resp.status === 401) {
            this.clearToken();
            // 跳登录页；保留当前 hash 以便登录后回跳（可选）
            const cur = window.location.pathname;
            const base = cur.includes('/pages/') ? '../login.html' : 'login.html';
            window.location.href = base;
            throw new Error('未登录或登录已过期');
        }
        return resp;
    },

    /**
     * 检查服务器健康状态
     */
    async checkHealth() {
        const dot = document.getElementById('healthDot');
        const text = document.getElementById('healthText');

        if (!dot || !text) return;

        try {
            const response = await fetch(`${this.API_BASE}/health`);
            const data = await response.json();
            if (data.status === 'healthy') {
                dot.className = 'health-dot online';
                text.textContent = '在线';
            } else {
                dot.className = 'health-dot offline';
                text.textContent = '离线';
            }
        } catch (error) {
            dot.className = 'health-dot offline';
            text.textContent = '离线';
        }
    },

    /**
     * 显示状态消息
     * @param {string} message - 消息内容
     * @param {boolean} isError - 是否为错误消息
     */
    showStatus(message, isError = false) {
        const statusEl = document.getElementById('statusMessage');
        if (statusEl) {
            statusEl.textContent = message;
            statusEl.className = `status-message show ${isError ? 'error' : 'success'}`;
            setTimeout(() => {
                statusEl.classList.remove('show');
            }, 5000);
        }

        // 同时显示全局 fixed Toast，确保用户在页面任何位置都能看到
        let toast = document.getElementById('globalToast');
        if (!toast) {
            toast = document.createElement('div');
            toast.id = 'globalToast';
            toast.style.cssText = 'position:fixed;top:20px;left:50%;transform:translateX(-50%);padding:12px 24px;border-radius:8px;z-index:9999;font-size:14px;font-weight:500;box-shadow:0 4px 12px rgba(0,0,0,0.15);transition:opacity 0.3s,top 0.3s;opacity:0;pointer-events:none;max-width:80%;word-break:break-word;';
            document.body.appendChild(toast);
        }
        toast.textContent = message;
        toast.style.background = isError ? '#fee2e2' : '#c6f6d5';
        toast.style.color = isError ? '#742a2a' : '#22543d';
        toast.style.border = isError ? '1px solid #fc8181' : '1px solid #9ae6b4';
        toast.style.top = '20px';
        toast.style.opacity = '1';

        if (this._toastTimer) clearTimeout(this._toastTimer);
        this._toastTimer = setTimeout(() => {
            toast.style.opacity = '0';
            toast.style.top = '0px';
        }, 5000);
    },

    /**
     * 检查登录状态，未登录则跳转。
     * CAS 接入后：有 token 即放行（真正校验靠后端中间件 401 踢回），
     * 避免每页 init 都同步打 /auth/me 阻塞渲染。
     * 同时异步拉取 /auth/me 缓存 is_admin，供 applyAdminVisibility 显隐管理 UI。
     * @returns {boolean} 是否已登录
     */
    checkAuth() {
        const token = this.getToken();
        if (!token) {
            window.location.href = '../login.html';
            return false;
        }
        // 异步拉取当前用户信息（含 is_admin），不阻塞页面渲染
        this._fetchMe();
        return true;
    },

    /** 当前用户信息缓存（含 is_admin），由 _fetchMe 填充 */
    currentUser: null,

    /** 异步拉取 /auth/me，缓存用户信息并刷新 admin-only 显隐 */
    async _fetchMe() {
        try {
            const resp = await this.apiFetch(`${this.API_BASE}/auth/me`);
            if (resp.ok) {
                this.currentUser = await resp.json();
                this.applyAdminVisibility(!!this.currentUser.is_admin);
            }
        } catch (_) {
            // 401 已由 apiFetch 处理跳转；其它错误忽略，admin UI 保持隐藏
        }
    },

    /**
     * 按 is_admin 显隐所有 .admin-only 元素。
     * admin 时加 admin-shown 类显示；非 admin 时移除（CSS 默认 display:none）。
     * @param {boolean} isAdmin
     */
    applyAdminVisibility(isAdmin) {
        this.currentUser = this.currentUser || {};
        this.currentUser.is_admin = isAdmin;
        document.querySelectorAll('.admin-only').forEach(el => {
            el.classList.toggle('admin-shown', !!isAdmin);
        });
    },

    /**
     * 初始化页面（登录检查 + 健康检查）
     */
    initPage() {
        if (!this.checkAuth()) return false;
        this.checkHealth();
        return true;
    },

    /**
     * 设置按钮加载状态
     * @param {HTMLElement} btn - 按钮元素
     * @param {HTMLElement} btnText - 按钮文本元素
     * @param {boolean} loading - 是否处于加载状态
     * @param {string} originalText - 原始文本（恢复时使用）
     */
    setButtonLoading(btn, btnText, loading, originalText = null) {
        if (loading) {
            btn.disabled = true;
            if (btnText) {
                btnText.dataset.originalText = btnText.innerHTML;
                btnText.innerHTML = '<span class="spinner"></span> 生成中...';
            }
        } else {
            btn.disabled = false;
            if (btnText) {
                const text = originalText || btnText.dataset.originalText;
                if (text) btnText.innerHTML = text;
            }
        }
    },

    /**
     * 统一展示任务完成结果（单条 / 批量）。
     *
     * 各 TTS 页面的 onCompleted 回调统一调本函数，避免每页各写一份
     * displayTaskResult 导致行为分裂（弱版页面在 audio_url 缺失时静默不动作、
     * 按钮卡死在 loading）。本函数保证：
     *   1. 无论成败都重新启用 generateBtn（及 batchGenerateBtn 若存在）；
     *   2. 总是显示 resultSection；
     *   3. audio_url 解析带 taskData.result.audio_url 兜底；
     *   4. 批量结果交给各页 opts.onBatch 回调自行渲染（各页批量 UI 不同）。
     *
     * @param {Object} taskData - 任务数据（SSE 的 evt.data 或轮询的完整响应）
     * @param {Object} opts - { onBatch(taskData): 批量结果自定义渲染, prefix: 文件名前缀 }
     */
    displayTaskResult(taskData, opts = {}) {
        const resultSection = document.getElementById('resultSection');
        if (resultSection) resultSection.style.display = 'block';

        // 状态元素：部分页面静态写 resultStatus，部分页面用 JS 动态创建 queueGenStatus
        const statusEl = document.getElementById('resultStatus')
            || document.getElementById('queueGenStatus');
        const setStatus = (html, bg, color) => {
            if (statusEl) {
                statusEl.innerHTML = html;
                if (bg) statusEl.style.background = bg;
                if (color) statusEl.style.color = color;
            }
        };

        const enableButtons = () => {
            const gb = document.getElementById('generateBtn');
            if (gb) gb.disabled = false;
            const bgb = document.getElementById('batchGenerateBtn');
            if (bgb) bgb.disabled = false;
        };

        // 批量任务：交给页面自定义渲染
        if (taskData.batch_results && taskData.batch_results.length > 0) {
            const audioPlayer = document.getElementById('audioPlayer');
            const downloadLink = document.getElementById('downloadLink');
            if (audioPlayer) audioPlayer.style.display = 'none';
            if (downloadLink) downloadLink.style.display = 'none';
            if (opts.onBatch) {
                opts.onBatch(taskData);
            } else {
                setStatus(`✅ 批量生成完成！共 ${taskData.batch_results.length} 个音频`, '#e8f5e9', '#2e7d32');
            }
            enableButtons();
            if (resultSection) resultSection.scrollIntoView({ behavior: 'smooth' });
            return;
        }

        // 单条任务
        const audioUrl = taskData.audio_url
            || (taskData.result && taskData.result.audio_url)
            || '';
        if (audioUrl) {
            const url = audioUrl.startsWith('http') ? audioUrl : `${this.API_BASE}${audioUrl}`;
            const audioPlayer = document.getElementById('audioPlayer');
            if (audioPlayer) {
                audioPlayer.src = url;
                audioPlayer.style.display = 'block';
            }
            const downloadLink = document.getElementById('downloadLink');
            if (downloadLink) {
                downloadLink.href = url;
                const prefix = opts.prefix || 'tts';
                downloadLink.download = url.split('/').pop() || `${prefix}_${taskData.task_id || Date.now()}.wav`;
                downloadLink.style.display = 'inline-flex';
            }
            setStatus('✅ 生成完成！', '#e8f5e9', '#2e7d32');
            this.showStatus('音频生成完成！');
        } else {
            setStatus('✅ 任务已完成，但未返回音频地址', '#fff3e0', '#e65100');
        }
        enableButtons();
        if (resultSection) resultSection.scrollIntoView({ behavior: 'smooth' });
    },

    /**
     * 模式切换（用于有多个模式的页面）
     * @param {string} mode - 目标模式
     * @param {Object} options - 配置选项
     */
    switchMode(mode, options = {}) {
        const tabSelector = options.tabSelector || '.mode-tab';
        const contentSelector = options.contentSelector || '.mode-content';
        const activeClass = options.activeClass || 'active';

        // 移除所有活动状态
        document.querySelectorAll(tabSelector).forEach(t => t.classList.remove(activeClass));
        document.querySelectorAll(contentSelector).forEach(c => c.classList.remove(activeClass));

        // 添加当前活动状态
        if (event && event.target) {
            event.target.classList.add(activeClass);
        }

        const contentEl = document.getElementById(`mode-${mode}`);
        if (contentEl) {
            contentEl.classList.add(activeClass);
        }

        return mode;
    },

    /**
     * 显示生成结果
     * @param {Object} data - API 返回的数据
     * @param {Object} options - 配置选项
     */
    showResult(data, options = {}) {
        const audioPlayer = document.getElementById(options.audioPlayerId || 'audioPlayer');
        const downloadLink = document.getElementById(options.downloadLinkId || 'downloadLink');
        const resultSection = document.getElementById(options.resultSectionId || 'resultSection');
        // 下载文件名优先用调用方显式传入；否则取服务器真实文件名（audio_url 的 basename，
        // 已带指令词/文本摘要/短时间戳）；都没有才回退到默认名。
        const audioUrl = data.audio_url || '';
        const filename = options.filename
            || (audioUrl && audioUrl.split('/').pop())
            || `result_${Date.now()}.wav`;

        if (audioPlayer) {
            audioPlayer.src = data.audio_url || `${this.API_BASE}${data.audio_url}`;
        }
        if (downloadLink) {
            downloadLink.href = data.audio_url || `${this.API_BASE}${data.audio_url}`;
            downloadLink.download = filename;
        }
        if (resultSection) {
            resultSection.style.display = 'block';
        }
    },

    /**
     * 通用的 POST 请求封装
     * @param {string} endpoint - API 端点
     * @param {FormData} formData - 表单数据
     * @returns {Promise<Object>} 响应数据
     */
    async postForm(endpoint, formData) {
        const response = await this.apiFetch(`${this.API_BASE}${endpoint}`, {
            method: 'POST',
            body: formData
        });

        if (!response.ok) {
            const errorData = await response.json().catch(() => ({}));
            throw new Error(errorData.detail || `请求失败: ${response.status}`);
        }

        return await response.json();
    },

    /**
     * 加载说话人列表
     * @param {string} selectId - 下拉框 ID
     * @param {string} defaultText - 默认选项文本
     */
    async loadSpeakers(selectId, defaultText = '-- 请选择说话人 --') {
        const selectEl = document.getElementById(selectId);
        if (!selectEl) return [];

        try {
            const response = await this.apiFetch(`${this.API_BASE}/speakers`);
            const data = await response.json();
            if (data.success) {
                const speakers = data.speakers || [];
                const options = speakers.map(s => `<option value="${s.id}">${s.name}</option>`).join('');
                selectEl.innerHTML = `<option value="">${defaultText}</option>` + options;
                return speakers;
            }
        } catch (e) {
            console.error('加载说话人失败:', e);
        }
        return [];
    },

    // ==================== 任务事件订阅（SSE 实时通知 + 轮询兜底）====================
    // 单条生成页统一用此方法替代 setInterval 轮询 /tasks/{id}/status。
    // 全局共享一个 EventSource 连接（/tasks/events），按 taskId 分发事件给各页回调。
    // SSE 断连自动重连；额外启动低频兜底轮询（每 5s 拉一次状态）防丢事件。
    _taskEventSource: null,
    _taskSubscribers: {},   // { taskId: callbacks }
    _taskPollTimers: {},    // { taskId: intervalId }  兜底轮询
    _handledTerminals: {},  // { taskId: true } 已处理过终态，幂等去重

    subscribeTask(taskId, callbacks) {
        // callbacks: { onCompleted(data), onFailed(data), onProcessing(data), onQueued(data), onError(msg) }
        if (this._taskSubscribers[taskId]) {
            // 同一任务重复订阅会静默覆盖旧回调，告警以便排查
            console.warn(`[SSE] taskId ${taskId} 已订阅，覆盖旧回调`);
        }
        this._taskSubscribers[taskId] = callbacks;
        this._ensureTaskEventStream();
        // 立即拉一次状态（不等 SSE 事件），让 UI 快速反映已存在的状态
        this._pollTaskOnce(taskId);
        // 启动兜底轮询（5s 一次），SSE 正常时也可作纠偏
        this._startTaskFallbackPoll(taskId);
    },

    unsubscribeTask(taskId) {
        delete this._taskSubscribers[taskId];
        delete this._handledTerminals[taskId];
        if (this._taskPollTimers[taskId]) {
            clearInterval(this._taskPollTimers[taskId]);
            delete this._taskPollTimers[taskId];
        }
        // 无订阅者时关闭 SSE 连接
        if (Object.keys(this._taskSubscribers).length === 0 && this._taskEventSource) {
            this._taskEventSource.close();
            this._taskEventSource = null;
        }
    },

    _ensureTaskEventStream() {
        if (this._taskEventSource) return;
        try {
            // 安全说明：EventSource 无法自定义 Authorization 头，只能把 JWT 拼入 URL ?token=。
            // 已在后端 core/security.py 将 ?token= 回退限制为仅 /tasks/events 等流式/下载路径，
            // 其它路径一律拒绝 URL token，缩小泄露面。注意 token 可能出现在访问日志/Referer 中，
            // 后续可改为后端签发短期一次性 SSE token 进一步降低风险。
            const token = this.getToken();
            const tokenQs = token ? `?token=${encodeURIComponent(token)}` : '';
            this._taskEventSource = new EventSource(`${this.API_BASE}/tasks/events${tokenQs}`);
            this._taskEventSource.addEventListener('task_update', (e) => {
                try {
                    const evt = JSON.parse(e.data);
                    this._dispatchTaskEvent(evt);
                } catch (err) {
                    console.error('[SSE] 解析任务事件失败:', err);
                }
            });
            this._taskEventSource.onerror = () => {
                // EventSource 自动重连，兜底轮询保持运行
                console.warn('[SSE] 任务事件流断开，自动重连中，兜底轮询保持运行');
            };
        } catch (e) {
            console.error('[SSE] 初始化失败，回退纯轮询:', e);
        }
    },

    _dispatchTaskEvent(evt) {
        const taskId = evt.task_id;
        const cb = this._taskSubscribers[taskId];
        if (!cb) return;
        const status = evt.event;  // submitted|processing|progress|completed|failed|cancelled
        const data = evt.data || {};
        if (status === 'completed') {
            if (this._finalizeTask(taskId)) return;  // 终态幂等：已处理过则跳过
            cb.onCompleted && cb.onCompleted(data);
        } else if (status === 'failed' || status === 'cancelled') {
            if (this._finalizeTask(taskId)) return;  // 终态幂等：已处理过则跳过
            cb.onFailed && cb.onFailed(data);
        } else if (status === 'processing') {
            cb.onProcessing && cb.onProcessing(data);
        } else if (status === 'submitted' || status === 'queued' || status === 'pending') {
            cb.onQueued && cb.onQueued(data);
        }
    },

    // 任务到达终态后停止该任务的兜底轮询；返回 true 表示该终态已被处理过（幂等去重）
    _finalizeTask(taskId) {
        if (this._handledTerminals[taskId]) return true;  // 已处理过，忽略重复
        this._handledTerminals[taskId] = true;
        if (this._taskPollTimers[taskId]) {
            clearInterval(this._taskPollTimers[taskId]);
            delete this._taskPollTimers[taskId];
        }
        return false;
    },

    _startTaskFallbackPoll(taskId) {
        if (this._taskPollTimers[taskId]) return;
        this._taskPollTimers[taskId] = setInterval(() => this._pollTaskOnce(taskId), 5000);
    },

    async _pollTaskOnce(taskId) {
        const cb = this._taskSubscribers[taskId];
        if (!cb) return;
        try {
            const resp = await this.apiFetch(`${this.API_BASE}/tasks/${taskId}/status`);
            if (!resp.ok) {
                cb.onError && cb.onError(`HTTP ${resp.status}`);
                return;
            }
            const data = await resp.json();
            if (!data.success) return;
            if (data.status === 'completed') {
                if (this._finalizeTask(taskId)) return;  // 终态幂等：已处理过则跳过
                cb.onCompleted && cb.onCompleted(data);
            } else if (data.status === 'failed' || data.status === 'cancelled') {
                if (this._finalizeTask(taskId)) return;  // 终态幂等：已处理过则跳过
                cb.onFailed && cb.onFailed(data);
            } else if (data.status === 'processing') {
                cb.onProcessing && cb.onProcessing(data);
            } else {
                cb.onQueued && cb.onQueued(data);
            }
        } catch (e) {
            // 网络抖动等，忽略；SSE 与下次轮询会重试
        }
    }
};

// 全局快捷函数（兼容旧代码）
const checkHealth = () => VersTTS.checkHealth();
const showStatus = (msg, err) => VersTTS.showStatus(msg, err);
const initPage = () => VersTTS.initPage();
// 注意：switchMode 不再提供全局快捷方式，各页面应使用 VersTTS.switchMode() 或自行定义
