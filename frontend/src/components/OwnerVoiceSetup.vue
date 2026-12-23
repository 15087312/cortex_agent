<script setup>
import { ref, computed, onUnmounted } from 'vue'
import { useSensitiveSetupStore } from '@/stores/sensitiveSetup.js'
import { blobToWav16k } from '@/utils/audioWav.js'

const props = defineProps({
  existingOwner: { type: Boolean, default: false },
  existingOwnerName: { type: String, default: '' },
  modelOwnerName: { type: String, default: '主人' },
  modelReplaceExisting: { type: Boolean, default: false },
  modelOldOwnerAction: { type: String, default: 'demote' },
  samples: { type: Array, default: () => [null, null, null] },
})

const emit = defineEmits([
  'update:modelOwnerName',
  'update:modelReplaceExisting',
  'update:modelOldOwnerAction',
  'update:samples',
  'delete-owner',
])

const store = useSensitiveSetupStore()

const PROMPTS = [
  '第 1 句（请清晰朗读 4-6 秒）：今天天气不错，我是这台电脑的主人，帮我整理今天的日程。',
  '第 2 句（请清晰朗读 4-6 秒）：以后常开麦克风时，只需要听我的声音，旁人的对话请直接忽略。',
  '第 3 句（请清晰朗读 4-6 秒）：记住我的声纹特征，只有在确认是我说话时才唤醒桌宠和助手。',
]

const recordingIdx = ref(-1)
const requestingIdx = ref(-1)
const recordSeconds = ref(0)
const sampleDurations = ref([0, 0, 0])
const micError = ref('')
const testing = ref(false)
const testResult = ref(null)

let _recorder = null
let _stream = null
let _timer = null
let _chunks = []
let _testTimer = null
let _testStream = null
let _testRecorder = null

const recordedCount = computed(() => (props.samples || []).filter(Boolean).length)
const allRecorded = computed(() => recordedCount.value >= 3)

function _stopStream() {
  if (_timer) { clearInterval(_timer); _timer = null }
  if (_stream) {
    try { _stream.getTracks().forEach((t) => t.stop()) } catch {}
    _stream = null
  }
  _recorder = null
}

function _pickSupportedMimeType() {
  if (typeof MediaRecorder === 'undefined' || typeof MediaRecorder.isTypeSupported !== 'function') {
    return ''
  }
  const candidates = [
    'audio/webm;codecs=opus',
    'audio/webm',
    'audio/mp4',
    'audio/ogg;codecs=opus',
  ]
  for (const c of candidates) {
    try {
      if (MediaRecorder.isTypeSupported(c)) return c
    } catch {}
  }
  return ''
}

function _getMicStreamWithTimeout(timeoutMs = 8000) {
  if (!navigator?.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== 'function') {
    return Promise.reject(new Error('当前运行环境不支持浏览器麦克风采集，请点击右侧“上传音频”或检查浏览器安全上下文。'))
  }
  if (typeof MediaRecorder === 'undefined') {
    return Promise.reject(new Error('当前运行环境不支持 MediaRecorder 录音，请使用“上传音频”。'))
  }
  return new Promise((resolve, reject) => {
    let settled = false
    const tid = setTimeout(() => {
      if (settled) return
      settled = true
      reject(new Error('请求麦克风超时：请在系统设置 → 隐私与安全性 → 麦克风中勾选 Cortex/Python 后重启客户端。'))
    }, timeoutMs)
    navigator.mediaDevices.getUserMedia({ audio: true }).then(
      (stream) => {
        if (settled) {
          try { stream.getTracks().forEach((t) => t.stop()) } catch {}
          return
        }
        settled = true
        clearTimeout(tid)
        resolve(stream)
      },
      (err) => {
        if (settled) return
        settled = true
        clearTimeout(tid)
        reject(err)
      },
    )
  })
}

async function toggleRecord(idx) {
  micError.value = ''
  if (recordingIdx.value === idx) {
    if (_recorder && _recorder.state !== 'inactive') {
      _recorder.stop()
    }
    return
  }
  if (requestingIdx.value !== -1) return
  if (recordingIdx.value !== -1) {
    if (_recorder && _recorder.state !== 'inactive') _recorder.stop()
    _stopStream()
  }
  requestingIdx.value = idx
  try {
    const stream = await _getMicStreamWithTimeout(8000)
    _stream = stream
    _chunks = []
    const mime = _pickSupportedMimeType()
    const rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)
    _recorder = rec
    requestingIdx.value = -1
    recordingIdx.value = idx
    recordSeconds.value = 0
    const startedAt = Date.now()
    _timer = setInterval(() => {
      recordSeconds.value = Math.round((Date.now() - startedAt) / 100) / 10
    }, 100)

    rec.ondataavailable = (ev) => {
      if (ev.data && ev.data.size > 0) _chunks.push(ev.data)
    }
    rec.onstop = async () => {
      const dur = Math.round((Date.now() - startedAt) / 100) / 10
      const rawBlob = new Blob(_chunks, { type: rec.mimeType || mime || 'audio/webm' })
      _stopStream()
      const wavBlob = await blobToWav16k(rawBlob)
      const next = [...(props.samples || [null, null, null])]
      next[idx] = wavBlob
      sampleDurations.value[idx] = dur
      emit('update:samples', next)
      recordingIdx.value = -1
    }
    rec.start()
  } catch (e) {
    const name = e?.name || ''
    if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
      micError.value = '麦克风权限被拒绝：请先在“系统权限”步骤授权麦克风，或在系统设置中允许后重启。'
    } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
      micError.value = '未检测到可用麦克风设备，请检查输入设备或改用“上传音频”。'
    } else {
      micError.value = e?.message || '无法访问麦克风，请先在“系统权限”中授予麦克风权限。'
    }
    requestingIdx.value = -1
    recordingIdx.value = -1
    _stopStream()
  }
}

function onFileSelected(idx, ev) {
  micError.value = ''
  const file = ev?.target?.files?.[0]
  if (!file) return
  const next = [...(props.samples || [null, null, null])]
  next[idx] = file
  sampleDurations.value[idx] = -1
  emit('update:samples', next)
}

async function runOwnerTest() {
  micError.value = ''
  testResult.value = null
  testing.value = true
  let stream = null
  try {
    stream = await _getMicStreamWithTimeout(8000)
    _testStream = stream
    const chunks = []
    const mime = _pickSupportedMimeType()
    const rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream)
    _testRecorder = rec
    await new Promise((resolve) => {
      rec.ondataavailable = (ev) => { if (ev.data?.size) chunks.push(ev.data) }
      rec.onstop = resolve
      rec.start()
      _testTimer = setTimeout(() => { if (rec.state !== 'inactive') rec.stop() }, 3000)
    })
    const rawBlob = new Blob(chunks, { type: rec.mimeType || 'audio/webm' })
    const wavBlob = await blobToWav16k(rawBlob)
    const r = await store.testOwnerVoice(wavBlob)
    testResult.value = r?.data || null
  } catch (e) {
    micError.value = e?.body?.message || e?.message || '主人声音测试失败'
  } finally {
    if (_testTimer) { clearTimeout(_testTimer); _testTimer = null }
    _testRecorder = null
    if (stream) {
      try { stream.getTracks().forEach((t) => t.stop()) } catch {}
    }
    _testStream = null
    testing.value = false
  }
}

onUnmounted(() => {
  if (_recorder && _recorder.state !== 'inactive') {
    try { _recorder.stop() } catch {}
  }
  _stopStream()
  if (_testTimer) { clearTimeout(_testTimer); _testTimer = null }
  if (_testRecorder && _testRecorder.state !== 'inactive') {
    try { _testRecorder.stop() } catch {}
  }
  if (_testStream) {
    try { _testStream.getTracks().forEach((t) => t.stop()) } catch {}
    _testStream = null
  }
})
</script>

<template>
  <div class="owner-voice-setup" data-test="owner-voice-setup">
    <p class="ov-desc">
      仅用于本机声纹身份验证，不会上传云端，也不保存原始录音文件。录入 3 段不同短句后，才可开启常开麦克风。
    </p>

    <div class="ov-row">
      <label class="ov-label">主人称呼</label>
      <input
        class="input"
        data-test="owner-name-input"
        :value="modelOwnerName"
        @input="emit('update:modelOwnerName', $event.target.value)"
        placeholder="主人"
      />
    </div>

    <div v-if="existingOwner" class="ov-existing" data-test="owner-existing-banner">
      <div>当前已配置主人声纹：<strong>{{ existingOwnerName || '主人' }}</strong></div>
      <div class="ov-existing-actions">
        <label class="ov-check">
          <input
            type="checkbox"
            data-test="owner-replace-checkbox"
            :checked="modelReplaceExisting"
            @change="emit('update:modelReplaceExisting', $event.target.checked)"
          />
          <span>确认替换现有主人声纹</span>
        </label>
        <select
          v-if="modelReplaceExisting"
          class="input"
          :value="modelOldOwnerAction"
          @change="emit('update:modelOldOwnerAction', $event.target.value)"
        >
          <option value="demote">旧主人降级为普通成员</option>
          <option value="delete">删除旧主人档案</option>
        </select>
        <button type="button" class="btn btn-sm" data-test="owner-test-btn" :disabled="testing" @click="runOwnerTest">
          {{ testing ? '测试录音中(3s)...' : '立即测试识别' }}
        </button>
        <button type="button" class="btn btn-sm btn-danger" data-test="owner-delete-btn" @click="emit('delete-owner')">
          删除主人声纹
        </button>
      </div>
      <div v-if="testResult" class="ov-test-result" data-test="owner-test-result">
        {{
          testResult.matched
            ? `验证通过（主人：${testResult.speaker}，相似度 ${Math.round((testResult.similarity || 0) * 100)}%）`
            : (testResult.reason === 'embedding_dim_mismatch' || testResult.reason === 'backend_mismatch'
              ? '未通过：声纹模型已升级，请重新录制并替换主人声纹'
              : (testResult.reason === 'extract_failed'
                ? '未通过：录音过短或不够清晰，未能提取声纹'
                : `未通过（相似度 ${Math.round((testResult.similarity || 0) * 100)}%，原因：${testResult.reason || '不匹配'}）`))
        }}
      </div>
    </div>

    <div class="ov-samples">
      <div v-for="(prompt, idx) in PROMPTS" :key="idx" class="ov-sample-card" :data-test="`owner-sample-${idx}`">
        <div class="ov-sample-prompt">{{ prompt }}</div>
        <div class="ov-sample-actions">
          <button
            type="button"
            class="btn btn-sm"
            :class="{ 'btn-primary': recordingIdx === idx }"
            :disabled="requestingIdx !== -1 && requestingIdx !== idx"
            :data-test="`owner-record-btn-${idx}`"
            @click="toggleRecord(idx)"
          >
            {{
              requestingIdx === idx
                ? '正在请求麦克风...'
                : (recordingIdx === idx ? `停止录音 (${recordSeconds}s)` : (samples[idx] ? '重新录制' : '开始录制'))
            }}
          </button>
          <label class="btn btn-sm ov-upload-label">
            上传音频
            <input type="file" accept="audio/*" style="display:none" @change="onFileSelected(idx, $event)" />
          </label>
          <span class="ov-sample-state">
            <template v-if="samples[idx]">
              已就绪{{ sampleDurations[idx] > 0 ? ` (${sampleDurations[idx]}s)` : ' (文件)' }}
            </template>
            <template v-else>未录制</template>
          </span>
        </div>
      </div>
    </div>

    <div class="ov-summary">已录入 {{ recordedCount }} / 3 段样本{{ allRecorded ? '（提交时将执行质量与一致性检查）' : '' }}</div>
    <div v-if="micError" class="ov-error" data-test="owner-voice-error">{{ micError }}</div>
  </div>
</template>

<style scoped>
.owner-voice-setup { display: flex; flex-direction: column; gap: 10px; font-size: 13px; }
.ov-desc { margin: 0; color: var(--text-muted, #8b949e); line-height: 1.5; }
.ov-row { display: flex; align-items: center; gap: 10px; }
.ov-label { min-width: 72px; font-weight: 500; }
.ov-existing { padding: 10px; border: 1px solid var(--border-color, #30363d); border-radius: 8px; display: flex; flex-direction: column; gap: 8px; }
.ov-existing-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.ov-check { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.ov-samples { display: flex; flex-direction: column; gap: 8px; }
.ov-sample-card { padding: 10px; border: 1px solid var(--border-color, #30363d); border-radius: 8px; display: flex; flex-direction: column; gap: 6px; }
.ov-sample-prompt { line-height: 1.5; }
.ov-sample-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ov-upload-label { cursor: pointer; }
.ov-sample-state { color: var(--text-muted, #8b949e); font-size: 12px; }
.ov-summary { font-size: 12px; color: var(--text-muted, #8b949e); }
.ov-test-result { font-size: 12px; padding: 6px 8px; border-radius: 6px; background: rgba(88, 166, 255, 0.12); }
.ov-error { color: #f85149; font-size: 12px; }
</style>
