const { createApp, ref, computed, onMounted, watch } = Vue;

function useApi(tokenRef) {
  async function api(path, opts = {}) {
    const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    if (tokenRef.value) headers['Authorization'] = 'Bearer ' + tokenRef.value;
    const res = await fetch(path, { ...opts, headers });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText || '请求失败');
    return data;
  }
  return { api };
}

const PAGE_META = [
  { id: 'login', title: '登录' },
  { id: 'burst', title: '突发片投喂' },
  { id: 'preview', title: '拼包预览' },
  { id: 'formal', title: '正式报文册' },
  { id: 'cold', title: '残片冷库' },
  { id: 'airperf', title: '空口时延板' },
];

function fmtLatency(ms) {
  if (ms == null) return '—';
  const n = Number(ms);
  if (n > 120) return n.toFixed(1) + ' ms (越阈)';
  if (n > 80) return n.toFixed(1) + ' ms (偏高)';
  return n.toFixed(1) + ' ms';
}

function utf8Bytes(text) {
  return new TextEncoder().encode(text || '').length;
}


createApp({
  setup() {
    const token = ref(localStorage.getItem('fragrelay_token') || '');
    const page = ref(token.value ? 'burst' : 'login');
    const operator = ref(null);
    const error = ref('');
    const loading = ref(false);
    const { api } = useApi(token);

    const loginForm = ref({ username: 'mesh01', password: 'mesh01' });
    const gateways = ref([]);
    const recentFrags = ref([]);
    const openSessions = ref([]);
    const bitmapBoard = ref([]);
    const formalList = ref([]);
    const coldData = ref({ items: [], summary: {} });
    const airRows = ref([]);
    const protocolVersions = ref([]);
    const cut09Report = ref(null);
    const previewKey = ref('MSG-SEED-001');
    const previewData = ref(null);

    const burstForm = ref({
      session_key: 'MSG-LIVE-' + Date.now(),
      seq_no: 0,
      total: 3,
      payload_b64: '',
      checksum_hex: '',
      gateway_code: 'GW-NORTH-01',
      version_tag: 'mesh-burst-v3',
      payload_text: '第一片载荷',
    });

    async function doLogin() {
      error.value = '';
      loading.value = true;
      try {
        const data = await api('/api/auth/login', {
          method: 'POST',
          body: JSON.stringify(loginForm.value),
        });
        token.value = data.token;
        localStorage.setItem('fragrelay_token', data.token);
        operator.value = data;
        page.value = 'burst';
        await refreshAll();
      } catch (e) {
        error.value = e.message;
      } finally {
        loading.value = false;
      }
    }

    function logout() {
      token.value = '';
      localStorage.removeItem('fragrelay_token');
      operator.value = null;
      page.value = 'login';
    }

    async function refreshGateways() {
      gateways.value = await api('/api/mesh/gateways');
      protocolVersions.value = await api('/api/protocol/versions');
    }

    const selectedVersion = computed(() =>
      protocolVersions.value.find((v) => v.version_tag === burstForm.value.version_tag) || null
    );
    const versionLimit = computed(() =>
      selectedVersion.value ? Number(selectedVersion.value.max_payload_bytes) : null
    );
    const payloadByteLen = computed(() => utf8Bytes(burstForm.value.payload_text));
    const oversizeFlag = computed(() =>
      versionLimit.value != null && payloadByteLen.value > versionLimit.value
    );

    async function runCut09() {
      error.value = '';
      loading.value = true;
      try {
        cut09Report.value = await api('/api/cuts/cut09', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ version_tag: burstForm.value.version_tag, oversize_factor: 8 }),
        });
        await refreshAll();
      } catch (e) {
        error.value = e.message;
      } finally {
        loading.value = false;
      }
    }

    async function refreshBurst() {
      recentFrags.value = await api('/api/burst/recent');
      openSessions.value = await api('/api/mesh/sessions/open');
      bitmapBoard.value = await api('/api/bitmap/board');
    }

    async function refreshFormal() {
      formalList.value = await api('/api/formal/messages');
    }

    async function refreshCold() {
      coldData.value = await api('/api/cold/list');
    }

    async function refreshAir() {
      airRows.value = await api('/api/airperf/board');
    }

    function decodePayloadB64(b64) {
      if (!b64) return '';
      try {
        const bin = atob(String(b64).replace(/\s+/g, ''));
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        return new TextDecoder('utf-8', { fatal: false }).decode(bytes);
      } catch (e) {
        return '[载荷无法解码]';
      }
    }

    function previewAssembledText(data) {
      if (!data || !Array.isArray(data.fragments)) return '';
      return data.fragments
        .slice()
        .sort((a, b) => (a.seq_no || 0) - (b.seq_no || 0))
        .map((f) => decodePayloadB64(f.payload_b64))
        .join('');
    }

    function bitmapLabel(bm) {
      if (!bm) return '—/—';
      return (bm.received_count ?? 0) + '/' + (bm.total_fragments ?? 0);
    }

    function missingLabel(bm) {
      if (!bm || !Array.isArray(bm.missing) || !bm.missing.length) return '无';
      return bm.missing.join(',');
    }

    async function loadPreview() {
      error.value = '';
      try {
        previewData.value = await api('/api/preview/' + encodeURIComponent(previewKey.value));
      } catch (e) {
        previewData.value = null;
        error.value = e.message || '预览加载失败';
      }
    }

    async function refreshAll() {
      if (!token.value) return;
      await Promise.all([
        refreshGateways(),
        refreshBurst(),
        refreshFormal(),
        refreshCold(),
        refreshAir(),
      ]);
    }

    async function submitBurst() {
      error.value = '';
      const text = burstForm.value.payload_text || '';
      // cut09 客户端长度关（与服务端版本登记上限同源，服务端为权威关）。
      if (oversizeFlag.value) {
        error.value =
          `分片载荷 ${payloadByteLen.value} 字节超过版本 ${burstForm.value.version_tag} ` +
          `登记上限 ${versionLimit.value} 字节，禁出正式：已拦截，未发起投喂。`;
        return;
      }
      const b64 = btoa(unescape(encodeURIComponent(text)));
      burstForm.value.payload_b64 = b64;
      const enc = new TextEncoder();
      const raw = enc.encode(text);
      const seqBytes = enc.encode(String(burstForm.value.seq_no));
      const buf = new Uint8Array(seqBytes.length + raw.length);
      buf.set(seqBytes, 0);
      buf.set(raw, seqBytes.length);
      const hash = await crypto.subtle.digest('SHA-256', buf);
      burstForm.value.checksum_hex = Array.from(new Uint8Array(hash))
        .map((b) => b.toString(16).padStart(2, '0')).join('');
      const body = { ...burstForm.value };
      delete body.payload_text;
      loading.value = true;
      try {
        const res = await api('/api/burst/ingest', { method: 'POST', body: JSON.stringify(body) });
        burstForm.value.seq_no += 1;
        if (res.promoted) await refreshFormal();
        await refreshBurst();
      } catch (e) {
        error.value = e.message;
      } finally {
        loading.value = false;
      }
    }

    const navItems = computed(() =>
      PAGE_META.filter((p) => p.id !== 'login' || !token.value)
    );

    watch(page, async (p) => {
      if (!token.value && p !== 'login') page.value = 'login';
      if (p === 'preview' && token.value) await loadPreview();
    });

    onMounted(async () => {
      if (token.value) {
        try {
          await refreshAll();
        } catch (e) {
          logout();
        }
      }
    });

    return {
      token, page, operator, error, loading, loginForm, gateways,
      recentFrags, openSessions, bitmapBoard, formalList, coldData, airRows,
      previewKey, previewData, burstForm, navItems,
      doLogin, logout, submitBurst, refreshAll, loadPreview, PAGE_META,
      previewAssembledText, bitmapLabel, missingLabel, fmtLatency,
      protocolVersions, selectedVersion, versionLimit, payloadByteLen,
      oversizeFlag, cut09Report, runCut09,
    };
  },
  template: `
    <div>
      <header class="top-band" v-if="token">
        <div>
          <h1>FragRelay 应急 Mesh 网关</h1>
          <div class="sub">分片突发 · 位图齐套重装 · 非 TLV / 非 COBS</div>
        </div>
        <div>
          <span class="sub">{{ operator && operator.display_name }}</span>
          <button class="primary" style="margin-left:12px" @click="logout">退出</button>
        </div>
      </header>
      <nav class="nav-rail" v-if="token">
        <button v-for="p in PAGE_META.filter(x=>x.id!=='login')" :key="p.id"
          :class="{ active: page === p.id }" @click="page = p.id">{{ p.title }}</button>
        <button @click="refreshAll">刷新</button>
      </nav>
      <main class="main-stage">
        <p v-if="error" class="tag bad">{{ error }}</p>

        <section v-if="page === 'login'" class="card login-hero">
          <h2>Mesh 操作员登录</h2>
          <label>用户名</label>
          <input v-model="loginForm.username" autocomplete="username" />
          <label>口令</label>
          <input v-model="loginForm.password" type="password" autocomplete="current-password" />
          <button class="primary" :disabled="loading" @click="doLogin">进入控制台</button>
        </section>

        <section v-if="page === 'burst' && token" class="grid-2">
          <div class="card">
            <h2>突发片投喂</h2>
            <label>会话键</label>
            <input v-model="burstForm.session_key" />
            <label>网关</label>
            <select v-model="burstForm.gateway_code">
              <option v-for="g in gateways" :key="g.gateway_code" :value="g.gateway_code">
                {{ g.callsign }} ({{ g.gateway_code }})
              </option>
            </select>
            <label>协议版本（登记上限）</label>
            <select v-model="burstForm.version_tag">
              <option v-for="v in protocolVersions" :key="v.version_tag" :value="v.version_tag">
                {{ v.version_tag }} · 上限 {{ v.max_payload_bytes }} 字节{{ v.is_promotable ? '' : ' · 不可升册' }}
              </option>
            </select>
            <label>片序号 / 总片数</label>
            <div style="display:flex;gap:8px">
              <input type="number" v-model.number="burstForm.seq_no" />
              <input type="number" v-model.number="burstForm.total" />
            </div>
            <label>载荷明文</label>
            <textarea v-model="burstForm.payload_text" rows="3"></textarea>
            <p style="margin:6px 0">
              本片 <strong :class="oversizeFlag ? 'tag bad' : ''">{{ payloadByteLen }}</strong> /
              登记上限 <strong>{{ versionLimit == null ? '—' : versionLimit }}</strong> 字节
              <span v-if="oversizeFlag" class="tag bad">超长禁出正式 · 投喂已在前端拦下</span>
              <span v-else class="tag ok">在上限内</span>
            </p>
            <button class="primary" :disabled="loading || oversizeFlag" @click="submitBurst">投喂本片</button>
            <hr style="border-color:#2a3548;margin:14px 0" />
            <h2 style="font-size:1rem">cut09 主链路演练（甲路径口径）</h2>
            <p class="sub" style="color:#8b9bb4;font-size:0.8rem;margin:4px 0">
              上限内对照片升册；超长片与双片争用全部拒绝，正式零增、预览停住、冷库与时延板零增。
            </p>
            <button class="primary" :disabled="loading" @click="runCut09">跑 cut09 同源验收</button>
            <div v-if="cut09Report" style="margin-top:12px">
              <p>
                终态：
                <span :class="['tag', cut09Report.same_source_consistent ? 'ok' : 'bad']">
                  {{ cut09Report.status === 'enforced' ? '五面同源一致' : '假绿风险' }}
                </span>
                <span class="sub" style="color:#8b9bb4;margin-left:8px">{{ cut09Report.policy }}</span>
              </p>
              <table class="data">
                <tbody>
                  <tr><td>登记上限</td><td>{{ cut09Report.registered_limit_bytes }} 字节</td></tr>
                  <tr><td>对照片升册</td><td>{{ cut09Report.reproduction.control.formal_registered ? '是（唯一正式增量）' : '否' }}</td></tr>
                  <tr><td>超长片拦截</td><td>{{ cut09Report.reproduction.oversize.blocked ? '是' : '否' }} · 入账 {{ cut09Report.reproduction.oversize.ingress_rows }} 行 · 预览停住 {{ cut09Report.reproduction.oversize.preview_frozen ? '是' : '否' }}</td></tr>
                  <tr><td>双片争用</td><td>{{ cut09Report.reproduction.contention.attempts.every(a=>a.blocked) ? '两片均拒' : '有漏放' }} · 入账 {{ cut09Report.reproduction.contention.ingress_rows }} 行</td></tr>
                  <tr><td>正式报文增量</td><td>{{ cut09Report.surfaces.formal_delta }}</td></tr>
                  <tr><td>残片冷库增量</td><td>{{ cut09Report.surfaces.cold_delta }}（甲路径不收超长原片）</td></tr>
                  <tr><td>时延板增量</td><td>{{ cut09Report.surfaces.air_board_delta }}（无超长假绿尖峰）</td></tr>
                  <tr><td>内存预算</td><td>{{ cut09Report.memory_budget_bytes }} 字节（拒绝路径不解码超长载荷）</td></tr>
                </tbody>
              </table>
            </div>
          </div>
          <div class="card">
            <h2>最近入站片</h2>
            <div class="table-wrap">
              <table class="data">
                <thead><tr><th>会话</th><th>序</th><th>网关</th><th>字节</th></tr></thead>
                <tbody>
                  <tr v-for="f in recentFrags" :key="f.id">
                    <td>{{ f.session_key }}</td><td>{{ f.seq_no }}</td>
                    <td>{{ f.gateway_code }}</td><td>{{ f.payload_len }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>

        <section v-if="page === 'preview' && token">
          <div class="card">
            <h2>拼包预览</h2>
            <p class="sub" style="color:#8b9bb4;font-size:0.8rem">cut09：超长片在长度关被拒，不开会话、不拼正文，预览停在上一片。</p>
            <label>会话键</label>
            <input v-model="previewKey" />
            <button class="primary" @click="loadPreview">加载预览</button>
            <div v-if="previewData" style="margin-top:16px">
              <p>位图齐套： <span :class="['tag', (previewData.bitmap && previewData.bitmap.is_complete) ? 'ok' : 'warn']">
                {{ bitmapLabel(previewData.bitmap) }}
              </span></p>
              <div class="bitmap-bar">{{ (previewData.bitmap && previewData.bitmap.mask_hex) || '—' }}</div>
              <div class="preview-box">{{ previewAssembledText(previewData) }}</div>
            </div>
          </div>
          <div class="card">
            <h2>开窗会话</h2>
            <table class="data">
              <thead><tr><th>会话</th><th>网关呼号</th><th>位图</th><th>缺失</th></tr></thead>
              <tbody>
                <tr v-for="s in openSessions" :key="s.id">
                  <td>{{ s.session_key }}</td>
                  <td>{{ s.callsign }}</td>
                  <td>{{ bitmapLabel(s.bitmap) }}</td>
                  <td>{{ missingLabel(s.bitmap) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <section v-if="page === 'formal' && token" class="card">
          <h2>正式报文册</h2>
          <p class="sub" style="color:#8b9bb4;font-size:0.8rem">cut09：超长片禁出正式，正式条数对超长投喂零增（升册闸二次核对版本上限）。</p>
          <table class="data">
            <thead><tr><th>报文 UID</th><th>网关</th><th>字节</th><th>升册时间</th></tr></thead>
            <tbody>
              <tr v-for="m in formalList" :key="m.id">
                <td>{{ m.message_uid }}</td>
                <td>{{ m.callsign }}</td>
                <td>{{ m.body_bytes }}</td>
                <td>{{ m.promoted_at }}</td>
              </tr>
            </tbody>
          </table>
          <div v-for="m in formalList" :key="'b'+m.id" class="preview-box" style="margin-top:12px">
            {{ m.body_text }}
          </div>
        </section>

        <section v-if="page === 'cold' && token" class="card">
          <h2>残片冷库</h2>
          <p class="sub" style="color:#8b9bb4;font-size:0.8rem">当班甲路径：超长片拒绝即终态，不入残片冷库（不启用乙路径裁剪确认）。</p>
          <p>存量 {{ coldData.summary.total }} 片</p>
          <table class="data">
            <thead><tr><th>会话</th><th>序</th><th>网关</th><th>原因</th></tr></thead>
            <tbody>
              <tr v-for="c in coldData.items" :key="c.id">
                <td>{{ c.session_key }}</td><td>{{ c.seq_no }}</td>
                <td>{{ c.gateway_code }}</td><td>{{ c.reason }}</td>
              </tr>
            </tbody>
          </table>
        </section>

        <section v-if="page === 'airperf' && token" class="card">
          <h2>空口时延板</h2>
          <p class="sub" style="color:#8b9bb4;font-size:0.8rem">cut09：超长片不产生空口样本，板上不会把超长尖峰画成准时齐套；真实越阈仍如实标红。</p>
          <table class="data">
            <thead><tr><th>网关</th><th>样本 ms</th><th>阈值</th><th>预算内</th></tr></thead>
            <tbody>
              <tr v-for="a in airRows" :key="a.id">
                <td>{{ a.callsign }}</td>
                <td>{{ fmtLatency(a.sample_ms) }}</td>
                <td>{{ a.threshold_ms }}</td>
                <td><span :class="['tag', a.within_budget ? 'ok' : 'bad']">{{ a.within_budget ? '是' : '否' }}</span></td>
              </tr>
            </tbody>
          </table>
        </section>
      </main>
    </div>
  `,
}).mount('#app');
