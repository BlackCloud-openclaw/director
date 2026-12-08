window.AssetTable = {
    props: ['assets', 'isExtracting', 'isStoryboarding', 'generatingId', 'batchRunning'],
    emits: ['generate', 'edit', 'preview', 'refresh', 'review-status'],
    template: `
        <div class="table-scroll">
            <table class="review-table">
                <thead>
                    <tr>
                        <th style="width: 50px;">ID</th>
                        <th style="width: 80px;">类型</th>
                        <th style="width: 120px;">名称</th>
                        <th style="width: 150px;">描述</th>
                        <th>Image Prompt (EN)</th>
                        <th style="width: 120px; text-align: center;">资产图</th>
                        <th style="width: 90px; text-align: center;">审核</th>
                        <th style="width: 150px; text-align: center;">操作</th>
                    </tr>
                </thead>
                <tbody>
                    <tr v-for="asset in assets" :key="asset.id">
                        <td class="text-gray-400">#{{ asset.id }}</td>
                        <td><span class="bg-gray-700 text-gray-300 px-2 py-0.5 rounded text-xs">{{ asset.asset_type }}</span></td>
                        <td class="font-bold text-gray-200">{{ asset.name }}</td>
                        <td class="text-gray-400 truncate" :title="asset.description">{{ asset.description }}</td>
                        <td class="text-gray-500 font-mono text-xs truncate" :title="asset.image_prompt">{{ asset.image_prompt }}</td>
                        <td style="text-align: center;">
                            <img v-if="asset.image_path" :src="'/assets/' + asset.image_path" class="force-thumbnail" @click="$emit('preview', asset.image_path)">
                            <button v-else-if="generatingId === asset.id" disabled class="w-full h-full text-xs text-gray-400 bg-[#121212] rounded">生成中...</button>
                            <button v-else @click="$emit('generate', asset)" class="bg-purple-600 hover:bg-purple-500 text-white text-xs px-2 py-1 rounded">🎨 生成</button>
                        </td>
                        <td style="text-align: center;">
                            <span v-if="asset.review_status === 'approved'" class="bg-green-900 text-green-300 text-xs px-2 py-0.5 rounded block mb-1">已通过</span>
                            <span v-else-if="asset.review_status === 'rejected'" class="bg-red-900 text-red-300 text-xs px-2 py-0.5 rounded block mb-1">已驳回</span>
                            <div class="flex gap-1 justify-center">
                                <button @click="$emit('review-status', asset, 'approved')" class="bg-green-700 hover:bg-green-600 text-white text-xs px-2 py-1 rounded">通过</button>
                                <button @click="$emit('review-status', asset, 'rejected')" class="bg-red-700 hover:bg-red-600 text-white text-xs px-2 py-1 rounded">驳回</button>
                            </div>
                        </td>
                        <td style="text-align: center;">
                            <button @click="$emit('generate', asset)" class="bg-purple-600 text-white text-xs px-2 py-1 rounded mb-1 block w-full">重绘</button>
                            <button @click="$emit('edit', asset)" class="bg-gray-600 text-white text-xs px-2 py-1 rounded block w-full">重置</button>
                        </td>
                    </tr>
                    <tr v-if="assets.length === 0">
                        <td colspan="8" style="text-align: center; padding: 40px; color: #666;">暂无资产，请在上方提取。</td>
                    </tr>
                </tbody>
            </table>
        </div>
    `
}