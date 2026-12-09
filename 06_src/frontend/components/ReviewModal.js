window.ReviewModal = {
    props: ['shot', 'globalStyle'],
    emits: ['close', 'preview', 'shot-reviewed'],
    data() {
        return { kfList: [], videoSegments: [], loading: false, batchRunning: false, batchTimer: null,
                 videoJobId: null, videoProgress: "", videoTimer: null,
                 editingKfId: null, kfEditForm: { image_prompt: "", image_prompt_cn: "" },
                 stitchedPath: "" }
    },
    watch: {
        shot: {
            immediate: true,
            handler(newShot) {
                if (newShot && newShot.id) {
                    this.stitchedPath = newShot.stitched_path || ""
                    this.loadData(newShot.id)
                }
            }
        }
    },
    methods: {
        async loadData(shotId) {
            this.loading = true;
            try {
                const res = await fetch(`/api/shots/${shotId}/keyframes`)
                const data = await res.json()
                this.kfList = data.keyframes || []
                
                const vRes = await fetch(`/api/shots/${shotId}/video_segments`)
                const vData = await vRes.json()
                this.videoSegments = vData.video_segments || []
            } catch (e) { console.error(e) }
            finally { this.loading = false }
        },
        fmtChars(s) { try { const arr = JSON.parse(s || "[]"); return arr.join("、") || "—"; } catch (e) { return s || "—"; } },
        async reviewShot(status) {
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/review`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status })
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "审核失败")
                this.$emit('shot-reviewed')
                alert(`镜头 ${this.shot.shot_no} 已标记为「${status === 'approved' ? '通过' : '驳回'}」`)
            } catch (e) { alert("审核失败：" + e.message) }
        },
        async reviewKf(kf, status) {
            try {
                const res = await fetch(`/api/keyframes/${kf.id}/review`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status })
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "审核失败")
                kf.review_status = status
            } catch (e) { alert("审核失败：" + e.message) }
        },
        async generateVideos() {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/generate-videos`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                // 接入 job 轮询：实时进度、可取消、完成后自动刷新片段列表
                this.videoJobId = data.job_id
                this.videoProgress = "视频任务已启动..."
                this.startVideoPolling()
            } catch (e) { alert("视频生成启动失败：" + e.message) }
        },
        startVideoPolling() {
            if (this.videoTimer) clearInterval(this.videoTimer)
            const check = async () => {
                if (!this.videoJobId || !this.shot) return
                try {
                    const res = await fetch(`/api/job/${this.videoJobId}`)
                    const data = await res.json()
                    this.videoProgress = data.progress || ""
                    // 拼接任务完成后带回成片路径，立即展示播放器
                    if (data.status === 'done' && data.result && data.result.stitched_path) {
                        this.stitchedPath = data.result.stitched_path
                    }
                    if (data.status === 'done' || data.status === 'error' || data.status === 'cancelled') {
                        this.stopVideoPolling()
                        alert(data.message || data.error || "视频任务结束")
                        this.loadData(this.shot.id)
                    }
                } catch (e) { console.error("轮询视频任务失败:", e) }
            }
            check()
            this.videoTimer = setInterval(check, 4000)
        },
        stopVideoPolling() {
            if (this.videoTimer) clearInterval(this.videoTimer)
            this.videoTimer = null
            this.videoJobId = null
            this.videoProgress = ""
        },
        async cancelVideoJob() {
            if (!this.videoJobId) return
            try {
                const res = await fetch(`/api/job/${this.videoJobId}/cancel`, { method: 'POST' })
                if (!res.ok) { const d = await res.json(); throw new Error(d.detail || "取消失败") }
                this.videoProgress = "已请求取消，等待当前片段渲染结束..."
            } catch (e) { alert("取消失败：" + e.message) }
        },
        async reviewSegment(v, status) {
            try {
                const res = await fetch(`/api/video_segments/${v.id}/review`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status })
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "审核失败")
                v.review_status = status
            } catch (e) { alert("审核失败：" + e.message) }
        },
        async regenerateSegment(v) {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/video_segments/${v.id}/regenerate`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                // 复用视频任务轮询：进度、取消、完成后自动刷新
                this.videoJobId = data.job_id
                this.videoProgress = `正在重绘片段 KF${v.start_frame_no ?? '?'}→KF${v.end_frame_no ?? '?'}...`
                this.startVideoPolling()
            } catch (e) { alert("重绘启动失败：" + e.message) }
        },
        startKfEdit(kf) {
            this.editingKfId = kf.id
            this.kfEditForm = { image_prompt: kf.image_prompt || "", image_prompt_cn: kf.image_prompt_cn || "" }
        },
        cancelKfEdit() { this.editingKfId = null },
        async saveKfEdit(kf) {
            try {
                const res = await fetch(`/api/keyframes/${kf.id}/update`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(this.kfEditForm)
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "保存失败")
                kf.image_prompt = this.kfEditForm.image_prompt
                kf.image_prompt_cn = this.kfEditForm.image_prompt_cn
                this.editingKfId = null
            } catch (e) { alert("保存失败：" + e.message) }
        },
        async generateKfImage(kf) {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/keyframes/${kf.id}/generate-image`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ global_style: this.globalStyle || "" })
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                // 复用统一 job 轮询（进度/取消/完成刷新）
                this.videoJobId = data.job_id
                this.videoProgress = `正在生成关键帧 KF${kf.sequence_no}...`
                this.startVideoPolling()
            } catch (e) { alert("出图启动失败：" + e.message) }
        },
        async toggleContinuous(kf) {
            // 切换"与上一帧动作连续 / 硬切转场"：决定视频接龙是否为该帧对生成片段
            const next = !(kf.is_continuous !== false)
            try {
                const res = await fetch(`/api/keyframes/${kf.id}/update`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ is_continuous: next })
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "切换失败")
                kf.is_continuous = next
            } catch (e) { alert("切换失败：" + e.message) }
        },
        async stitchShot() {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/stitch`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                this.videoJobId = data.job_id
                this.videoProgress = "正在拼接成片..."
                this.startVideoPolling()
            } catch (e) { alert("拼接启动失败：" + e.message) }
        },
        async rejectAndRepair() {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/review`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ status: 'rejected' })
                })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "审核失败")
                this.$emit('shot-reviewed')
                // 驳回 → 立即自动修复重剪：补缺失/损坏片段 + 重新拼接，完成后镜头回到待审
                const r2 = await fetch(`/api/shots/${this.shot.id}/auto-repair`, { method: 'POST' })
                const d2 = await r2.json()
                if (!r2.ok) throw new Error(d2.detail || "修复启动失败")
                this.videoJobId = d2.job_id
                this.videoProgress = "自动修复重剪中..."
                this.startVideoPolling()
            } catch (e) { alert("驳回/修复失败：" + e.message) }
        },
        async reviewKfAi(kf) {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/keyframes/${kf.id}/visual-review`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                this.videoJobId = data.job_id
                this.videoProgress = `正在 AI 审核 KF${kf.sequence_no}...`
                this.startVideoPolling()
            } catch (e) { alert("AI 审核启动失败：" + e.message) }
        },
        async batchReviewShot() {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/visual-review`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                this.videoJobId = data.job_id
                this.videoProgress = "正在批量 AI 审核..."
                this.startVideoPolling()
            } catch (e) { alert("批量 AI 审核启动失败：" + e.message) }
        },
        async reviewSegAi(v) {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/video_segments/${v.id}/visual-review`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                this.videoJobId = data.job_id
                this.videoProgress = `正在 AI 审核片段 KF${v.start_frame_no ?? '?'}→KF${v.end_frame_no ?? '?'}...`
                this.startVideoPolling()
            } catch (e) { alert("AI 审核启动失败：" + e.message) }
        },
        async batchReviewSegments() {
            if (this.videoJobId) return
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/visual-review-segments`, { method: 'POST' })
                const data = await res.json()
                if (!res.ok) throw new Error(data.detail || "启动失败")
                this.videoJobId = data.job_id
                this.videoProgress = "正在批量 AI 审核视频片段..."
                this.startVideoPolling()
            } catch (e) { alert("批量 AI 审核启动失败：" + e.message) }
        },
        async batchRedrawAll() {
            if (this.batchRunning) return
            this.batchRunning = true
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/generate-all-keyframes`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ global_style: this.globalStyle || "" })
                })
                const data = await res.json()
                // 关键：如果后端报错，强行抛出异常，让 alert 弹出来！
                if (!res.ok) throw new Error(data.detail || "启动失败")
                
                alert("批量关键帧生成任务已启动，后台将逐帧生成，完成后自动刷新。")
                this.startBatchPolling()
            } catch (e) {
                alert("批量生成启动失败，后台返回原因：\n" + e.message)
                this.batchRunning = false
            }
        },
        startBatchPolling() {
            if (this.batchTimer) clearInterval(this.batchTimer)
            const check = async () => {
                if (!this.shot || !this.shot.id) return
                try {
                    const res = await fetch(`/api/shots/${this.shot.id}/keyframes`)
                    const data = await res.json()
                    this.kfList = data.keyframes || []
                    const allDone = this.kfList.length > 0 && this.kfList.every(k => !!(k.image_path && k.image_path.trim()))
                    if (allDone) {
                        clearInterval(this.batchTimer)
                        this.batchTimer = null
                        this.batchRunning = false
                        alert("所有关键帧已生成完成 ✅")
                    }
                } catch (e) { console.error("轮询关键帧失败:", e) }
            }
            check()
            this.batchTimer = setInterval(check, 5000)
        }
    },
    beforeUnmount() {
        if (this.batchTimer) clearInterval(this.batchTimer)
        this.stopVideoPolling()
    },
    template: `
        <div v-if="shot" class="fixed inset-0 z-50 bg-black/80 flex items-center justify-center p-4" @click.self="$emit('close')">
            <div class="bg-[#1e1e1e] border border-gray-700 rounded-lg w-full max-w-6xl max-h-[90vh] flex flex-col shadow-2xl">
                <div class="flex justify-between items-center p-4 border-b border-gray-800">
                    <div>
                        <h2 class="text-xl font-bold text-white">🎞️ 审片详情 · {{ shot.shot_no }}</h2>
                        <p class="text-gray-400 text-sm mt-1">{{ shot.visual_desc }}</p>
                    </div>
                    <div class="flex gap-2">
                        <button @click="reviewShot('approved')" class="bg-green-700 hover:bg-green-600 text-white px-4 py-2 rounded font-bold text-sm">✅ 镜头通过</button>
                        <button @click="reviewShot('rejected')" class="bg-red-700 hover:bg-red-600 text-white px-4 py-2 rounded font-bold text-sm">❌ 镜头驳回</button>
                        <button @click="batchRedrawAll" :disabled="batchRunning" class="bg-amber-600 hover:bg-amber-500 disabled:bg-gray-600 text-white px-4 py-2 rounded font-bold text-sm">⚡ 批量生成当前镜头关键帧</button>
                        <button @click="generateVideos" :disabled="videoJobId" class="bg-blue-600 hover:bg-blue-500 disabled:bg-gray-600 text-white px-4 py-2 rounded font-bold text-sm">🎬 生成当前镜头视频</button>
                        <button @click="stitchShot" :disabled="videoJobId || videoSegments.length === 0" class="bg-indigo-600 hover:bg-indigo-500 disabled:bg-gray-600 text-white px-4 py-2 rounded font-bold text-sm" title="把已生成的视频片段按帧序拼接为一个成片">🧵 拼接成片</button>
                        <button @click="$emit('close')" class="text-gray-400 hover:text-white px-2 text-2xl">✕</button>
                    </div>
                </div>
                
                <div class="p-4 overflow-y-auto flex-1">
                    <p v-if="shot.narration" class="text-gray-300 text-sm mb-3 leading-relaxed bg-[#111] border border-gray-800 rounded p-3">🎙️ 旁白：{{ shot.narration }}</p>
                    <div class="flex items-center gap-3 mb-3">
                        <h3 class="text-lg font-bold text-white">关键帧序列 ({{ kfList.length }} 张)</h3>
                        <button @click="batchReviewShot" :disabled="videoJobId" class="px-3 py-1 bg-cyan-700 hover:bg-cyan-600 disabled:bg-gray-600 text-white text-xs font-bold rounded">🤖 AI 视觉审核全部</button>
                        <span v-if="videoJobId && videoProgress.startsWith('正在')" class="text-sm text-gray-400">⏳ {{ videoProgress }}</span>
                    </div>
                    <div class="flex gap-4 overflow-x-auto pb-4">
                        <div v-for="kf in kfList" :key="kf.id" style="min-width: 300px; background: #111; padding: 10px; border-radius: 8px;">
                            <div class="flex justify-between items-center mb-2">
                                <p class="text-teal-400 font-bold">KF{{ kf.sequence_no }}</p>
                                <div class="flex gap-1 items-center">
                                    <button @click="toggleContinuous(kf)"
                                            class="text-xs px-1.5 py-0.5 rounded"
                                            :class="kf.is_continuous !== false ? 'bg-teal-900 text-teal-300' : 'bg-orange-900 text-orange-300'"
                                            :title="kf.is_continuous !== false ? '与上一帧动作连续，参与视频接龙；点击标记为硬切/转场' : '硬切/转场：不与此前帧生成视频；点击恢复连续'">{{ kf.is_continuous !== false ? '连续' : '硬切' }}</button>
                                    <span v-if="kf.ai_review"
                                          class="text-xs px-1.5 py-0.5 rounded"
                                          :class="kf.ai_review.verdict === 'pass' ? 'bg-emerald-900 text-emerald-300' : 'bg-red-900 text-red-300'"
                                          :title="((kf.ai_review.issues || []).join('；') + ' ' + (kf.ai_review.note || '')).trim() || '无备注'">🤖 {{ kf.ai_review.verdict === 'pass' ? '过' : '拒' }} {{ kf.ai_review.score }}</span>
                                    <span v-if="kf.review_status === 'approved'" class="bg-green-900 text-green-300 text-xs px-1.5 py-0.5 rounded">通过</span>
                                    <span v-else-if="kf.review_status === 'rejected'" class="bg-red-900 text-red-300 text-xs px-1.5 py-0.5 rounded">驳回</span>
                                    <button @click="reviewKfAi(kf)" :disabled="videoJobId" class="text-sm hover:scale-110 disabled:opacity-40" title="AI 视觉审核（llamacpp-qwen）">🤖</button>
                                    <button @click="startKfEdit(kf)" class="text-gray-400 hover:text-white text-sm" title="编辑 Prompt">✏️</button>
                                </div>
                            </div>
                            <div class="flex gap-1 mb-2">
                                <button @click="reviewKf(kf, 'approved')" class="flex-1 bg-green-800 hover:bg-green-700 text-white text-xs px-1 py-0.5 rounded">通过</button>
                                <button @click="reviewKf(kf, 'rejected')" class="flex-1 bg-red-800 hover:bg-red-700 text-white text-xs px-1 py-0.5 rounded">驳回</button>
                                <button @click="generateKfImage(kf)" :disabled="videoJobId" class="flex-1 bg-purple-700 hover:bg-purple-600 disabled:bg-gray-600 text-white text-xs px-1 py-0.5 rounded">{{ kf.image_path ? '重绘' : '🎨 出图' }}</button>
                            </div>
                            <div class="h-48 bg-black flex items-center justify-center mb-2 rounded overflow-hidden relative">
                                <img v-if="kf.image_path" :src="'/assets/' + kf.image_path" style="width: 100%; height: 100%; object-fit: cover; cursor: zoom-in;" @click="$emit('preview', kf.image_path)">
                                <span v-else class="text-gray-600">尚未生成</span>
                            </div>
                            <p class="text-amber-400 text-xs">垫图资产：{{ kf.referenced_assets || '—' }}</p>
                            <div v-if="editingKfId === kf.id" class="space-y-2 mt-1">
                                <textarea v-model="kfEditForm.image_prompt" rows="5" placeholder="英文生图提示词" class="w-full bg-[#121212] text-gray-300 border border-gray-700 rounded p-2 text-xs focus:outline-none focus:border-blue-500"></textarea>
                                <textarea v-model="kfEditForm.image_prompt_cn" rows="2" placeholder="中文画面描述（对照用）" class="w-full bg-[#121212] text-gray-300 border border-gray-700 rounded p-2 text-xs focus:outline-none focus:border-blue-500"></textarea>
                                <div class="flex gap-1">
                                    <button @click="saveKfEdit(kf)" class="flex-1 bg-blue-600 hover:bg-blue-500 text-white text-xs px-2 py-1 rounded font-bold">保存</button>
                                    <button @click="cancelKfEdit" class="flex-1 bg-gray-600 hover:bg-gray-500 text-white text-xs px-2 py-1 rounded">取消</button>
                                </div>
                            </div>
                            <template v-else>
                                <p class="text-gray-500 text-xs truncate" :title="kf.image_prompt">{{ kf.image_prompt }}</p>
                                <p v-if="kf.image_prompt_cn" class="text-gray-400 text-xs mt-1 leading-relaxed">{{ kf.image_prompt_cn }}</p>
                            </template>
                        </div>
                    </div>

                    <div v-if="stitchedPath" class="mt-6">
                        <h3 class="text-lg font-bold text-white mb-2">🎞️ 镜头成片</h3>
                        <video :src="'/clips/' + stitchedPath.replace('video/', '')" controls class="w-full max-w-3xl bg-black rounded"></video>
                        <div class="flex items-center gap-2 mt-2">
                            <button @click="reviewShot('approved')" :disabled="videoJobId" class="bg-green-700 hover:bg-green-600 disabled:bg-gray-600 text-white text-sm px-3 py-1.5 rounded font-bold">✅ 成片通过</button>
                            <button @click="rejectAndRepair" :disabled="videoJobId" class="bg-red-700 hover:bg-red-600 disabled:bg-gray-600 text-white text-sm px-3 py-1.5 rounded font-bold" title="标记驳回并自动补齐缺失/损坏片段、重新拼接成片">❌ 驳回并自动修复</button>
                            <span v-if="shot.review_status === 'rejected' && !videoJobId" class="text-xs text-red-400">当前为驳回状态，可点左侧按钮自动修复重剪</span>
                        </div>
                    </div>
                    <div class="flex items-center gap-3 mt-6 mb-3">
                        <h3 class="text-lg font-bold text-white">视频片段 ({{ videoSegments.length }})</h3>
                        <button @click="batchReviewSegments" :disabled="videoJobId || videoSegments.length === 0" class="px-3 py-1 bg-cyan-700 hover:bg-cyan-600 disabled:bg-gray-600 text-white text-xs font-bold rounded" title="对已生成视频的片段逐个 AI 视觉审核（抽帧送审）">🤖 AI 审核全部片段</button>
                        <span v-if="videoJobId" class="text-sm text-gray-400">⏳ {{ videoProgress }}</span>
                        <button v-if="videoJobId" @click="cancelVideoJob" class="px-3 py-1 bg-red-700 hover:bg-red-600 text-white text-xs font-bold rounded">✕ 取消任务</button>
                    </div>
                    <div class="flex gap-4 flex-wrap">
                        <div v-for="v in videoSegments" :key="v.id" style="width: 250px;">
                            <video v-if="v.video_path" :src="'/clips/' + v.video_path.replace('video/', '')" controls class="w-full bg-black rounded"></video>
                            <div v-else class="w-full h-32 bg-black flex items-center justify-center text-gray-600 rounded text-sm">渲染中...</div>
                            <p class="text-teal-400 text-xs font-bold mt-2">KF{{ v.start_frame_no ?? '?' }} → KF{{ v.end_frame_no ?? '?' }}</p>
                            <div v-if="v.ai_review" class="mt-1 text-xs px-1.5 py-0.5 rounded"
                                 :class="v.ai_review.verdict === 'pass' ? 'bg-emerald-900 text-emerald-300' : 'bg-red-900 text-red-300'"
                                 :title="((v.ai_review.issues || []).join('；') + ' ' + (v.ai_review.note || '')).trim() || '无备注'">🤖 {{ v.ai_review.verdict === 'pass' ? '过' : '拒' }} {{ v.ai_review.score }}：{{ v.ai_review.note || '' }}</div>
                            <div class="flex items-center gap-1 mt-2">
                                <span v-if="v.review_status === 'approved'" class="flex-1 bg-green-900 text-green-300 text-xs px-1.5 py-0.5 rounded text-center">通过</span>
                                <span v-else-if="v.review_status === 'rejected'" class="flex-1 bg-red-900 text-red-300 text-xs px-1.5 py-0.5 rounded text-center">驳回</span>
                                <span v-else class="flex-1"></span>
                                <button @click="regenerateSegment(v)" :disabled="videoJobId" class="bg-blue-800 hover:bg-blue-700 disabled:bg-gray-600 text-white text-xs px-2 py-0.5 rounded" title="只重新渲染这一段">重绘</button>
                                <button @click="reviewSegment(v, 'approved')" class="bg-green-800 hover:bg-green-700 text-white text-xs px-2 py-0.5 rounded">通过</button>
                                <button @click="reviewSegment(v, 'rejected')" class="bg-red-800 hover:bg-red-700 text-white text-xs px-2 py-0.5 rounded">驳回</button>
                                <button @click="reviewSegAi(v)" :disabled="videoJobId || !v.video_path" class="text-sm hover:scale-110 disabled:opacity-40 text-white" title="AI 视觉审核该片段（抽帧送审）">🤖</button>
                            </div>
                        </div>
                        <div v-if="videoSegments.length === 0" class="text-gray-500 text-sm">暂无视频片段</div>
                    </div>
                </div>
            </div>
        </div>
    `
}
