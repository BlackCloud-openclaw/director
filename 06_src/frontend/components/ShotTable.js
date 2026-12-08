window.ShotTable = {
    props: ['shots'],
    emits: ['review', 'edit'],
    methods: {
        fmtChars(s) { try { const arr = JSON.parse(s || "[]"); return arr.join("、") || "—"; } catch (e) { return s || "—"; } },
        fmtDialogue(s) { try { const arr = JSON.parse(s || "[]"); return arr.join(" / ") || "—"; } catch (e) { return s || "—"; } }
    },
    template: `
        <div class="table-scroll">
            <table class="review-table">
                <thead>
                    <tr>
                        <th style="width: 80px;">镜头号</th>
                        <th style="width: 120px;">场景</th>
                        <th style="width: 120px;">人物</th>
                        <th style="width: 100px;">时长·帧数</th>
                        <th style="width: 80px; text-align: center;">审核</th>
                        <th style="width: 200px;">原著文本</th>
                        <th>画面描述</th>
                        <th style="width: 100px;">操作</th>
                    </tr>
                </thead>
                <tbody>
                    <tr v-for="shot in shots" :key="shot.id" @click="$emit('review', shot)" style="cursor: pointer;">
                        <td class="text-purple-300 font-mono">{{ shot.shot_no }}</td>
                        <td class="text-gray-300">{{ shot.scene_name }}</td>
                        <td class="text-gray-400 truncate">{{ fmtChars(shot.characters) }}</td>
                        <td style="text-align: center;">
                            <span class="bg-blue-900 text-blue-300 text-xs px-1.5 py-0.5 rounded">{{ shot.duration }}s</span>
                            <span class="bg-teal-900 text-teal-300 text-xs px-1.5 py-0.5 rounded">{{ shot.keyframe_count }} 帧</span>
                        </td>
                        <td class="text-gray-500 text-xs truncate" :title="shot.source_text">{{ shot.source_text }}</td>
                        <td class="text-gray-300 truncate" :title="shot.visual_desc">{{ shot.visual_desc }}</td>
                        <td style="text-align: center;">
                            <span v-if="shot.review_status === 'approved'" class="bg-green-900 text-green-300 text-xs px-1.5 py-0.5 rounded">通过</span>
                            <span v-else-if="shot.review_status === 'rejected'" class="bg-red-900 text-red-300 text-xs px-1.5 py-0.5 rounded">驳回</span>
                            <span v-else class="bg-gray-700 text-gray-400 text-xs px-1.5 py-0.5 rounded">待审</span>
                        </td>
                        <td style="text-align: center;" @click.stop>
                            <button @click="$emit('edit', shot)" class="bg-gray-600 text-white text-xs px-2 py-1 rounded">重置</button>
                        </td>
                    </tr>
                    <tr v-if="shots.length === 0">
                        <td colspan="8" style="text-align: center; padding: 40px; color: #666;">暂无分镜，请点击上方生成。</td>
                    </tr>
                </tbody>
            </table>
        </div>
    `
}