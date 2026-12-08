window.ReviewModal = {
    props: ['shot', 'globalStyle'],
    emits: ['close', 'preview', 'shot-reviewed'],
    data() {
        return { kfList: [], videoSegments: [], loading: false, batchRunning: false, batchTimer: null }
    },
    watch: {
        shot: {
            immediate: true,
            handler(newShot) {
                if (newShot && newShot.id) this.loadData(newShot.id)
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
            try {
                const res = await fetch(`/api/shots/${this.shot.id}/generate-videos`, { method: 'POST' })
                if (!res.ok) throw new Error("启动失败")
                alert("视频生成任务已启动，请耐心等待后台渲染，稍后刷新页面查看。")
            } catch (e) { alert(e.message) }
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
                        <button @click="generateVideos" class="bg-blue-600 text-white px-4 py-2 rounded font-bold text-sm">🎬 生成当前镜头视频</button>
                        <button @click="$emit('close')" class="text-gray-400 hover:text-white px-2 text-2xl">✕</button>
                    </div>
                </div>
                
                <div class="p-4 overflow-y-auto flex-1">
                    <h3 class="text-lg font-bold text-white mb-3">关键帧序列 ({{ kfList.length }} 张)</h3>
                    <div class="flex gap-4 overflow-x-auto pb-4">
                        <div v-for="kf in kfList" :key="kf.id" style="min-width: 300px; background: #111; padding: 10px; border-radius: 8px;">
                            <div class="flex justify-between items-center mb-2">
                                <p class="text-teal-400 font-bold">KF{{ kf.sequence_no }}</p>
                                <span v-if="kf.review_status === 'approved'" class="bg-green-900 text-green-300 text-xs px-1.5 py-0.5 rounded">通过</span>
                                <span v-else-if="kf.review_status === 'rejected'" class="bg-red-900 text-red-300 text-xs px-1.5 py-0.5 rounded">驳回</span>
                            </div>
                            <div class="flex gap-1 mb-2">
                                <button @click="reviewKf(kf, 'approved')" class="flex-1 bg-green-800 hover:bg-green-700 text-white text-xs px-1 py-0.5 rounded">通过</button>
                                <button @click="reviewKf(kf, 'rejected')" class="flex-1 bg-red-800 hover:bg-red-700 text-white text-xs px-1 py-0.5 rounded">驳回</button>
                            </div>
                            <div class="h-48 bg-black flex items-center justify-center mb-2 rounded overflow-hidden relative">
                                <img v-if="kf.image_path" :src="'/assets/' + kf.image_path" style="width: 100%; height: 100%; object-fit: cover; cursor: zoom-in;" @click="$emit('preview', kf.image_path)">
                                <span v-else class="text-gray-600">尚未生成</span>
                            </div>
                            <p class="text-amber-400 text-xs">垫图资产：{{ kf.referenced_assets || '—' }}</p>
                            <p class="text-gray-500 text-xs truncate" :title="kf.image_prompt">{{ kf.image_prompt }}</p>
                            <p v-if="kf.image_prompt_cn" class="text-gray-400 text-xs mt-1 leading-relaxed">{{ kf.image_prompt_cn }}</p>
                        </div>
                    </div>

                    <h3 class="text-lg font-bold text-white mt-6 mb-3">视频片段</h3>
                    <div class="flex gap-4 flex-wrap">
                        <div v-for="v in videoSegments" :key="v.id" style="width: 250px;">
                            <video v-if="v.video_path" :src="'/clips/' + v.video_path.replace('video/', '')" controls class="w-full bg-black rounded"></video>
                            <div v-else class="w-full h-32 bg-black flex items-center justify-center text-gray-600 rounded text-sm">渲染中...</div>
                        </div>
                        <div v-if="videoSegments.length === 0" class="text-gray-500 text-sm">暂无视频片段</div>
                    </div>
                </div>
            </div>
        </div>
    `
}