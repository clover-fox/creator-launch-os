<template>
  <div class="page analysis">
    <h2 class="page-title with-help">资源推演 <HelpTip label="方案生成与生效">
                <div>按分析日期、本阶段资源和目标，排出内容动作与达人。方案生成即生效并计入投入。同日重新分析须确认替换，已有反馈的方案不能替换。</div>
      <div>时间窗和其他生效方案重叠时，本次只存为试算，原方案继续生效。同日重跑后若时间窗重叠，也只存试算。</div>
      <div>第 30 天起可复盘，分析结果会列出复盘判定和与上一次生效方案的变化。</div>
    </HelpTip></h2>
    <div class="layout">
      <el-card class="side" body-style="padding: 10px">
        <div class="toolbar">
          <span class="card-title">历史分析记录</span><span class="spacer" />
          <el-button size="small" type="primary" @click="startNew">新的分析</el-button>
        </div>
        <div class="spend muted" v-if="spend">已投入（生效方案合计）：<b>{{ spend.cost_wan }}</b> 万 · {{ spend.person_days }} 人天</div>
        <div v-for="r in list" :key="r.id" :class="['rec', { active: r.id === current?.id }]" @click="open(r.id)">
          <div class="rec-head">
            <span>第 {{ r.id }} 次 · {{ r.as_of }}</span>
            <el-tag size="small" :type="statusType(r.status)" effect="plain">{{ r.status === 'diagnostic' ? '诊断' : r.status === 'trial' ? '试算' : r.status_text }}</el-tag>
          </div>
          <div class="muted">{{ r.goal_label }} · {{ r.customers }} 家 · {{ r.cost_wan }} 万</div>
          <div class="muted" v-if="compareMode && r.id !== current?.id">
            <el-button text size="small" type="primary" @click.stop="pickCompare(r.id)">和它比</el-button>
          </div>
        </div>
        <div v-if="!list.length" class="muted">还没有分析记录。</div>
      </el-card>

      <div class="main">
        <!-- 输入 -->
        <el-card v-if="mode === 'new'">
          <template #header><span class="card-title">① 输入</span></template>
          <el-form label-width="120px" size="default">
            <el-form-item label="分析日期">
              <template #label>分析日期 <HelpTip label="分析日期">
                <div>「最近拜访日」取客户明细中最晚的接触日期。分析只使用所选日期当天及以前的拜访记录。</div>
              </HelpTip></template>
              <!-- 用原生日期框：键入什么，表单里就是什么；越界或不完整的日期标红并禁用提交，不会悄悄退回原日期再提交 -->
              <el-input v-model="form.as_of" type="date" min="2020-01-01" max="2100-12-31" style="width: 170px" :class="{ bad: errors.as_of }"
                        @input="(v: string) => (form.as_of = v)" @blur="onDateBlur" />
              <el-button size="small" style="margin-left: 8px" @click="form.as_of = defaults.today">今天</el-button>
              <el-button v-if="latestVisit" size="small" @click="form.as_of = latestVisit">最近拜访日 {{ latestVisit }}</el-button>
              <el-button v-for="n in quickDays" :key="n.label" size="small" @click="form.as_of = n.day">{{ n.label }}</el-button>
            </el-form-item>
            <div v-if="errors.as_of" class="field-error">{{ errors.as_of }}</div>
            <el-alert v-else-if="form.as_of > defaults.feedback_limit" type="warning" :closable="false"
              :title="`该日期超过当前可反馈范围（截至 ${defaults.feedback_limit}），请检查年份。过远的日期可能导致证据全部过期。`" />
            <el-form-item label="本阶段资源">
              <template #label>本阶段资源 <HelpTip label="本阶段资源">
                <div>默认带入「基础数据 › 资源上限」首轮这一行，可修改。所有数值都是本阶段的硬上限，之前的投入另计。</div>
                <div>预算、人天、活动和深度项都必填，0 表示本轮不用该资源。阶段天数为 1 到 {{ LIMITS.days }} 天。</div>
              </HelpTip></template>
              <div class="res-grid">
                <label v-for="k in resKeys" :key="k">
                  <span>{{ defaults.labels?.[k] }}</span>
                  <el-input-number v-model="form.resources[k]" :step="k === 'budget_wan' ? 0.5 : 1" :value-on-clear="null"
                                   :precision="k === 'budget_wan' || k === 'person_days' ? 2 : undefined" controls-position="right" size="small"
                                   :class="{ bad: errors[k] }" />
                  <span v-if="errors[k]" class="field-error">{{ errors[k] }}</span>
                </label>
              </div>
              <div v-if="windowEnd" class="window-dates">本阶段时间窗 {{ form.as_of }} 至 {{ windowEnd }}</div>
            </el-form-item>
            <el-form-item label="本轮目标">
              <template #label>本轮目标 <HelpTip label="本轮目标">
                <div><b>筛选意向</b>只排第一步动作（工作坊、演示、说明会）。先覆盖更多客户，再优先核实不确定项较多的客户。</div>
                <div><b>推进商机</b>只排第二步动作（评估、培训、门店培训）。优先排得分高的客户，并列出下一阶段的缺口。</div>
                <div><b>促成成交</b>只排预算采购和组织授权都至少 2 级的第二步动作，并列出距成交还缺什么。</div>
              </HelpTip></template>
              <el-radio-group v-model="form.goal">
                <el-radio-button v-for="(label, g) in defaults.goals" :key="g" :value="g">
                  {{ label }}
                </el-radio-button>
              </el-radio-group>
            </el-form-item>
            <el-button type="primary" :loading="running" :disabled="hasErrors" @click="runAnalysis">开始分析</el-button>
            <span v-if="hasErrors" class="field-error" style="margin-left: 8px">先改正上面标红的项</span>
          </el-form>
        </el-card>

        <template v-if="mode === 'view' && current">
          <el-card>
            <div class="toolbar">
              <span class="card-title" style="font-size: 16px">第 {{ current.id }} 次分析 · {{ current.as_of }} · {{ current.goal_label }}</span>
              <el-tag :type="statusType(current.status)">{{ current.status_text }}</el-tag>
              <span class="spacer" />
              <el-button size="small" @click="doReplay" :loading="replaying">重放核对</el-button>
              <HelpTip label="历史快照与重放">打开历史记录时读取分析当时保存的快照。重放用存档输入重新求解并核对结果。历史拜访可修改或删除，完整重放仅支持有快照的新分析记录。</HelpTip>
              <el-button size="small" @click="compareMode = !compareMode">{{ compareMode ? '取消对比' : '和另一条记录对比' }}</el-button>
            </div>
            <div v-if="current.work_items?.dispatched" class="dispatch">
              <span>截至 {{ current.work_items.day }}，已下发到行动清单 <b>{{ current.work_items.dispatched }}</b> 条：已反馈 {{ current.work_items.fed_back }} 条<template v-if="current.work_items.simulated">（其中模拟 {{ current.work_items.simulated }} 条）</template>，还没反馈 {{ current.work_items.open }} 条<template v-if="current.work_items.closed">，已关闭 {{ current.work_items.closed }} 条</template>。</span>
              <router-link :to="{ path: '/tasks', query: { on: current.work_items.day } }">去行动清单反馈 →</router-link>
              <el-button v-if="current.status === 'effective' && current.work_items.open" size="small" type="success" plain :loading="simulating" @click="simulatePlan">按这份方案生成模拟反馈</el-button>
              <span v-if="simProgress?.analysis_id === current.id" class="muted small">
                批次 #{{ simProgress.id }} {{ simProgress.state_text }} · 已写入 {{ simProgress.written }} 条，抽取中 {{ simProgress.extracting }} 条，失败 {{ simProgress.extract_failed }} 条
              </span>
              <HelpTip label="模拟反馈">演示用：AI 按每条行动写一条客户反馈原话，和业务员手填的反馈走同一条路，标「模拟」。已有反馈的行动会跳过。模型不可用时按规则模板生成。可在行动清单里按批次清理。</HelpTip>
            </div>
            <div v-else-if="current.status !== 'effective'" class="dispatch muted">这份记录不生效，不下发行动。</div>
            <el-alert v-if="current.snapshot?.conflict?.length" type="warning" :closable="false" show-icon style="margin: 8px 0"
                      title="只存为试算：不生效、不计投入、不替换任何方案">
              <div v-for="c in current.snapshot.conflict" :key="c.analysis_id">
                本阶段时间窗{{ c.text }}。
                <el-button text type="primary" size="small" @click="open(c.analysis_id)">打开第 {{ c.analysis_id }} 次 →</el-button>
              </div>
              <div>要生效，换一个不和生效方案时间窗重叠的分析日期或阶段天数（例如从那份方案时间窗结束的第二天起）。</div>
            </el-alert>
            <div class="muted meta">
              本阶段时间窗 {{ current.window_start }} 至 {{ current.window_end }}；资源：{{ resText(current.resources) }}。
              分析时间 {{ fmtTime(current.created_at) }}。规则版本 {{ current.rules_version }}。
              <span v-if="current.replaces_id">替换了第 {{ current.replaces_id }} 次分析（同一分析日期）。</span>
              <span v-if="current.replaced_by">已被第 {{ current.replaced_by }} 次分析替换，不计投入。</span>
            </div>
            <div v-if="replay" style="margin-top: 6px">
              <el-tag :type="replay.same ? 'success' : 'danger'">{{ replay.same ? '重放一致：用存下的输入重新求解，结果和原来完全相同' : '重放不一致：存档可能被改动过' }}</el-tag>
              <span class="muted mono" style="margin-left: 6px">{{ replay.replay_hash.slice(0, 12) }}</span>
            </div>
          </el-card>

          <!-- 对比任意两条 -->
          <el-card v-if="compareMode">
            <template #header><span class="card-title">两条记录对比 <HelpTip label="记录对比">在左侧列表点另一条记录下面的「和它比」。</HelpTip></span></template>
            <div v-if="!pair" class="muted">请选择另一条记录。</div>
            <DiffView v-else :diff="pair" />
          </el-card>

          <SolverTrace :record="current" v-if="current.result?.stages" />

          <!-- ② 方案 -->
          <el-card>
            <template #header>
              <div class="toolbar" style="margin: 0">
                <span class="card-title">② 方案：哪个动作投给哪家客户</span><span class="spacer" />
                <span class="muted" v-if="items.length">{{ items.length }} 家客户 · 花 {{ current.result.totals.cost_wan }} 万 · {{ current.result.totals.person_days }} 人天</span>
              </div>
            </template>
            <el-alert v-if="current.snapshot.empty" type="warning" :closable="false" show-icon
                      :title="`没有出方案：${current.snapshot.empty.text}`" :description="current.snapshot.empty.suggestion + '。这条只存为诊断记录，不生效。'" />
            <template v-else>
              <div class="grid-2">
                <div>
                  <div class="sub">本阶段资源用量 <HelpTip label="资源用量">数字依次为已用资源和本阶段上限。</HelpTip></div>
                  <CapUsage :caps="current.result.usage" />
                  <div class="sub" style="margin-top: 10px">资源额度对照 <HelpTip label="额度对照">{{ current.quota?.note }} 已投入为其他生效方案的合计。</HelpTip></div>
                  <table v-if="current.quota" class="quota">
                    <thead><tr><th></th><th>90 天额度</th><th>首轮额度</th><th>已投入</th><th>本轮用量</th><th>合计</th></tr></thead>
                    <tbody>
                      <tr v-for="l in current.quota.lines" :key="l.id" :class="{ over: l.over }">
                        <td>{{ l.label }}（{{ l.unit }}）</td>
                        <td>{{ l.cap_all ?? '未给' }}</td><td>{{ l.cap_first ?? '未给' }}</td>
                        <td>{{ l.spent }}</td><td :class="{ red: l.over_first }">{{ l.this }}</td><td :class="{ red: l.over_all }">{{ l.total }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-for="w in current.quota?.warnings || []" :key="w" class="red small">超出提醒：{{ w }}</div>
                </div>
                <div>
                  <div class="sub">求解顺序 <HelpTip label="求解顺序">
                    按顺序比较 {{ (current.result.stages || []).map((x: any) => `${x.name}（${x.value}）`).join(' → ') }}；最后按客户编号、动作编号排定。每家客户这次最多一个动作。
                  </HelpTip></div>
                  <div class="sub" style="margin-top: 8px" v-if="current.result.unspent.amount > 0">还剩 {{ current.result.unspent.amount }} 万没花，原因</div>
                  <ul class="reasons" v-if="current.result.unspent.amount > 0">
                    <li v-for="t in current.result.unspent.reasons" :key="t">{{ t }}</li>
                  </ul>
                </div>
              </div>
              <el-table :data="items" size="small" border style="margin-top: 10px">
                <el-table-column label="动作" min-width="150"><template #default="{ row }">{{ row.action_id }} {{ row.action_name }}</template></el-table-column>
                <el-table-column label="客户" min-width="130">
                  <template #default="{ row }"><router-link :to="{ path: '/opportunities', query: { customer: row.customer_id } }">{{ row.customer_id }} {{ row.customer_name }}</router-link></template>
                </el-table-column>
                <el-table-column label="走到哪一步" min-width="150"><template #default="{ row }">{{ row.stage_name || row.stage }}</template></el-table-column>
                <el-table-column label="花费" width="110"><template #default="{ row }">{{ row.unit_cost_wan }} 万 / {{ row.unit_person_days }} 人天</template></el-table-column>
                <el-table-column :label="current.goal === 'screen' ? '还不确定的方面' : '客户得分'" width="140">
                  <template #header v-if="current.goal !== 'screen'">客户得分 <HelpTip label="客户得分">八个维度等级相加后乘客群权重。「下一步承诺」取本次所排动作的等级。</HelpTip></template>
                  <template #default="{ row }">
                    <span v-if="current.goal === 'screen'">{{ row.unknown }} 项</span>
                    <span v-else>{{ row.score }}<HelpTip v-if="row.score_basis" label="本项得分明细">{{ row.score_basis }}</HelpTip></span>
                  </template>
                </el-table-column>
                <el-table-column :label="noteLabel" min-width="260">
                  <template #default="{ row }"><div v-for="n in row.notes" :key="n">{{ n }}</div></template>
                </el-table-column>
              </el-table>
            </template>
          </el-card>

          <!-- ③ 说明 -->
          <el-card>
            <template #header><span class="card-title">③ 说明
              <el-tag v-if="current.explanation" size="small" effect="plain">{{ current.explanation_source === 'ai' ? 'AI 生成' : '规则生成' }}</el-tag>
              <HelpTip label="方案说明来源">
                <div v-if="current.explanation_source === 'ai'">由 {{ current.explanation_model }} 根据此记录的快照生成，数字和客户编号已核对。</div>
                <div v-else>系统会核对 AI 写出的数字。AI 未连接或未通过核对时使用规则说明。</div>
                <div v-for="c in current.explanation_checks || []" :key="c">{{ c }}</div>
              </HelpTip>
            </span></template>
            <div v-if="current.explanation" class="md-body ai-box" v-html="md.render(current.explanation)"></div>
            <div v-else-if="explaining" class="muted">正在生成说明…</div>
            <div v-else class="muted">这条记录还没有说明。</div>
            <el-button v-if="!current.explanation" size="small" style="margin-top: 6px" :loading="explaining" @click="explain">生成说明</el-button>
          </el-card>

          <!-- AI 审方案 -->
          <el-card v-if="items.length">
            <template #header>
              <div class="toolbar" style="margin: 0">
                <span class="card-title">方案风险体检
                  <el-tag v-if="audit" size="small" effect="plain">{{ audit.source === 'ai' ? 'AI + 规则' : '规则' }}</el-tag>
                  <HelpTip label="方案风险体检">
                    <div>按这份方案生成时的快照查四类风险：证据过旧、只有一位联系人、原话撑不起打分、执行前还差条件。只提醒，不改方案。</div>
                    <div>AI 标的每条风险都要引用证据原话，系统逐字核对，对不上就只显示规则结果。</div>
                    <div v-for="c in audit?.checks || []" :key="c">{{ c }}</div>
                  </HelpTip>
                </span>
                <el-button size="small" :loading="auditing" @click="loadAudit(true)">{{ audit ? '重新体检' : '体检一遍' }}</el-button>
              </div>
            </template>
            <div v-if="!audit" class="muted">点「体检一遍」查看这份方案的风险。</div>
            <template v-else>
              <div v-if="audit.source !== 'ai' && audit.checks?.length" class="muted small">{{ audit.checks[0] }}</div>
              <div v-if="!audit.risks.length" class="muted">没有发现风险。</div>
              <el-table v-else :data="audit.risks" size="small" border>
                <el-table-column label="风险" width="130">
                  <template #default="{ row }"><el-tag size="small" :type="RISK_TAG[row.kind] || 'info'">{{ row.kind }}</el-tag></template>
                </el-table-column>
                <el-table-column label="行动" width="190"><template #default="{ row }">{{ row.action_id }} → {{ row.customer_id }} {{ row.customer_name }}</template></el-table-column>
                <el-table-column label="说明" min-width="220"><template #default="{ row }">{{ row.text }}</template></el-table-column>
                <el-table-column label="客户原话" min-width="200">
                  <template #default="{ row }"><span v-if="row.quote">「{{ row.quote }}」<span class="muted small">证据 #{{ row.evidence_ids.join('、#') }}</span></span><span v-else class="muted">—</span></template>
                </el-table-column>
                <el-table-column label="来源" width="70"><template #default="{ row }"><el-tag size="small" effect="plain" :type="row.source === 'ai' ? 'primary' : 'info'">{{ row.source === 'ai' ? 'AI' : '规则' }}</el-tag></template></el-table-column>
              </el-table>
            </template>
          </el-card>

          <!-- 一句话调方案 -->
          <el-card>
            <template #header><span class="card-title">一句话调方案
              <HelpTip label="一句话调方案">
                <div>只能调三样：本轮目标、客群权重（只对这次生效，不改全局设置）、资源上限（只能调低，不能超过原上限）。</div>
                <div>先把原方案和调整后的方案并排试算，不存记录、不派行动；满意再点「按调整生成」，按正常流程生成。</div>
                <div>指定客户、指定动作、改规则、改日期等要求不支持，会直接列出来。AI 没连上时可以用下面的表单调。</div>
              </HelpTip>
            </span></template>
            <div class="toolbar" style="margin: 0 0 8px">
              <el-input v-model="adjText" placeholder="例如：预算压到 12 万，独立数码店权重调到 1.5" maxlength="300" style="flex: 1" @keyup.enter="runAdjust(true)" />
              <el-button type="primary" :loading="adjusting" :disabled="!adjText.trim()" @click="runAdjust(true)">试算</el-button>
              <el-button text @click="showAdjForm = !showAdjForm">{{ showAdjForm ? '收起表单' : '用表单调' }}</el-button>
            </div>
            <div v-if="showAdjForm" class="adj-form">
              <span>目标
                <el-select v-model="adjForm.goal" size="small" style="width: 120px">
                  <el-option v-for="(label, g) in defaults.goals" :key="g" :label="label" :value="g" />
                </el-select>
              </span>
              <span v-for="k in ADJ_RES" :key="k">{{ defaults.labels[k] }}
                <el-input-number v-model="adjForm.resources[k]" size="small" :min="0" :max="current.resources[k]" controls-position="right" style="width: 110px" />
              </span>
              <span v-for="sg in store.segments" :key="sg.id">{{ sg.name }}权重
                <el-input-number v-model="adjForm.weights[sg.id]" size="small" :min="0.1" :max="5" :step="0.1" :precision="1" controls-position="right" style="width: 100px" />
              </span>
              <el-button size="small" :loading="adjusting" @click="runAdjust(false)">按表单试算</el-button>
            </div>
            <template v-if="adj">
              <el-alert v-if="adj.source === 'fallback'" type="warning" :closable="false" show-icon :title="adj.checks[0]" style="margin-bottom: 8px" />
              <el-alert v-for="u in adj.unsupported" :key="'u' + u" type="error" :closable="false" show-icon :title="`不支持，没有调：${u}`" style="margin-bottom: 6px" />
              <el-alert v-for="r in adj.rejected" :key="'r' + r" type="error" :closable="false" show-icon :title="`没有调：${r}`" style="margin-bottom: 6px" />
              <div v-if="adj.params && (adj.params.goal || Object.keys(adj.params.weights).length || Object.keys(adj.params.resources).length)" class="line">
                这次调整：<span v-if="adj.params.goal">目标 {{ defaults.goals[current.goal] }} → {{ defaults.goals[adj.params.goal] }}；</span>
                <span v-for="(w, sid) in adj.params.weights" :key="sid">{{ segName(String(sid)) }}权重 {{ current.snapshot.weights[sid] }} → {{ w }}（只对这次）；</span>
                <span v-for="(v, k) in adj.params.resources" :key="k">{{ defaults.labels[k] }} {{ current.resources[k] }} → {{ v }}；</span>
              </div>
              <div v-else-if="adj.source !== 'fallback'" class="muted">没有能调的参数，原方案不变。<template v-for="c in adj.checks.filter((x: string) => x.startsWith('本轮目标'))" :key="c">{{ c }}。</template></div>
              <div v-if="adj.trial" class="grid-2" style="margin-top: 8px">
                <div v-for="side in [{ t: '原参数（按现在的数据重算）', p: adj.base }, { t: '调整后', p: adj.trial }]" :key="side.t" class="diff-col">
                  <div class="sub">{{ side.t }} · {{ side.p.goal_label }}</div>
                  <div class="muted small">{{ side.p.totals.customers || 0 }} 家客户，花费 {{ side.p.totals.cost_wan || 0 }} 万</div>
                  <div v-for="it in side.p.items" :key="it.action_id + it.customer_id" class="line"
                       :class="{ added: side.p === adj.trial && adj.added.includes(`${it.action_id}→${it.customer_id}`),
                                 removed: side.p === adj.base && adj.removed.includes(`${it.action_id}→${it.customer_id}`) }">
                    {{ it.action_id }} {{ it.action_name }} → {{ it.customer_id }} {{ it.customer_name }}（{{ it.unit_cost_wan }} 万）
                  </div>
                  <div v-if="!side.p.items.length" class="muted">没有排出动作</div>
                </div>
              </div>
              <div v-if="adj.trial" class="toolbar" style="margin: 8px 0 0">
                <span class="small">新增 {{ adj.added.length }} 条、去掉 {{ adj.removed.length }} 条<template v-for="c in adj.checks.filter((x: string) => !x.startsWith('这是试算'))" :key="c">；{{ c }}</template>
                  <HelpTip label="试算说明">这是试算：没存记录、没派行动、没改全局权重。点「按调整生成」才按正常流程生成；同日替换需要确认，已有反馈时不能替换。</HelpTip>
                </span>
                <span v-if="adj.create_note && (adj.added.length || adj.removed.length)" class="small">{{ adj.create_note }}</span>
                <el-button v-if="adj.can_create" type="primary" size="small" :loading="running" @click="createAdjusted">按调整生成</el-button>
              </div>
            </template>
          </el-card>

          <!-- ④ 与上一次生效方案对比 -->
          <el-card>
            <template #header><span class="card-title">④ 和上一次生效方案比</span></template>
            <DiffView v-if="current.previous" :diff="current.previous" />
            <div v-else class="muted">这是第一份方案，没有可比的上一次生效方案。</div>
          </el-card>

          <!-- 复盘判定 -->
          <el-card>
            <template #header>
              <div class="toolbar" style="margin: 0">
                <span class="card-title">客群复盘判定 <HelpTip label="复盘取数">
                  <div>{{ current.snapshot.review?.source_text || `取截至 ${current.as_of} 的拜访记录。` }} 第 {{ current.id }} 次分析（{{ current.status_text }}）。</div>
                  <div v-if="!current.snapshot.review?.is_review">复盘日为 {{ current.snapshot.review?.review_day }}。到时开始生效，判为暂停的客群不再排进后续方案。</div>
                </HelpTip></span>
                <el-tag size="small" v-if="current.snapshot.review?.is_review" type="warning">已到复盘日 {{ current.snapshot.review.review_day }}</el-tag>
                <el-tag v-else type="info" size="small">试看 · 复盘日 {{ current.snapshot.review?.review_day }}</el-tag>
              </div>
            </template>
            <el-table :data="current.snapshot.review?.cohorts || []" size="small" border>
              <el-table-column label="客群" width="120"><template #default="{ row }">{{ segName(row.segment_id) }}</template></el-table-column>
              <el-table-column label="结论" width="120">
                <template #default="{ row }"><el-tag size="small" :type="row.paused ? 'danger' : row.verdict === '维持' ? 'info' : 'success'">{{ row.verdict }}</el-tag></template>
              </el-table-column>
              <el-table-column label="达标 / 期初" width="100"><template #default="{ row }">{{ row.achieved }} / {{ row.enrolled }}</template></el-table-column>
              <el-table-column prop="completed" label="已完成" width="80" />
              <el-table-column prop="lost" label="失访" width="70" />
              <el-table-column prop="blocked" label="阻断" width="70" />
              <el-table-column label="已投入" width="90"><template #default="{ row }">{{ row.actual_cost }} 万</template></el-table-column>
              <el-table-column label="依据" min-width="200"><template #default="{ row }">{{ row.basis || (row.additional_budget ? `可追加 ${row.additional_budget} 万` : '—') }}</template></el-table-column>
            </el-table>
            <div class="muted" style="margin-top: 6px" v-if="Object.keys(current.snapshot.paused_segments || {}).length">
              这次没排的客群：<span v-for="(why, sid) in current.snapshot.paused_segments" :key="sid">{{ segName(String(sid)) }}「已暂停」（{{ why }}）；</span>
            </div>
          </el-card>

          <!-- 复盘对照原话 -->
          <el-card v-if="current.previous_id">
            <template #header>
              <div class="toolbar" style="margin: 0">
                <span class="card-title">上一轮行动复盘：对照客户原话
                  <el-tag v-if="recap?.source === 'ai'" size="small" effect="plain">含 AI 对照说明</el-tag>
                  <HelpTip label="复盘对照原话">
                    <div>{{ recap?.note || '逐条列上一轮下发的行动、截至这次分析日的反馈原话和进展。' }}</div>
                    <div>进展、阶段升降、加码、暂停都按规则算；AI 只摘录反馈原话，系统逐字核对。</div>
                    <div>进展：没反馈为「未反馈」；有反馈但没抽出证据为「证据不足」；阶段升了为「有进展」、降了为「退步」；阶段没变时客户分涨为「有进展」、跌为「分数下降」（多是证据到期）。</div>
                    <div>客户分是八个维度直接相加（未乘客群权重）；权重有变化另列。「这个动作的承诺」是这家对上一轮动作的下一步承诺等级。</div>
                    <div v-for="c in recap?.checks || []" :key="c">{{ c }}</div>
                  </HelpTip>
                </span>
                <el-button size="small" :loading="recapping" @click="loadRecap(true)">AI 对照说明</el-button>
              </div>
            </template>
            <div v-if="!recap" class="muted">正在读取…</div>
            <template v-else>
              <div v-if="recap.source !== 'ai' && recap.checks?.length" class="muted small">{{ recap.checks[0] }}</div>
              <div class="muted small" v-if="recap.previous">上一轮：第 {{ recap.previous.id }} 次分析（{{ recap.previous.as_of }}，{{ recap.previous.goal_label }}，截止 {{ recap.previous.window_end }}）</div>
              <div v-if="recap.unfed.length" class="red small" style="margin: 4px 0">还没反馈：{{ recap.unfed.join('、') }}</div>
              <el-table :data="recap.rows" size="small" border style="margin-top: 6px">
                <el-table-column label="上一轮行动" width="170"><template #default="{ row }">{{ row.action_id }} {{ row.action_name }}<div class="muted small">{{ row.customer_id }} {{ row.customer_name }}</div></template></el-table-column>
                <el-table-column label="反馈原话" min-width="260">
                  <template #default="{ row }">
                    <div v-if="!row.quotes.length" class="muted">没有反馈</div>
                    <div v-for="q in row.quotes" :key="q.visit_id" class="line">
                      <span class="muted small">{{ q.date }} 拜访 #{{ q.visit_id }}</span>
                      <el-tag v-if="q.simulated" size="small" type="warning" effect="plain" class="kind-tag">模拟</el-tag>
                      「{{ q.text }}」
                      <div v-if="q.evidence.length" class="muted small">抽出：{{ q.evidence.map((e: any) => `${e.name} ${e.value} 级`).join('、') }}</div>
                    </div>
                    <div v-if="row.summary" class="ai-line">AI 摘录与规则对照：{{ row.summary }}</div>
                  </template>
                </el-table-column>
                <el-table-column label="进展" width="90"><template #default="{ row }"><el-tag size="small" :type="PROGRESS_TAG[row.progress] || 'info'">{{ row.progress }}</el-tag></template></el-table-column>
                <el-table-column label="阶段" width="150"><template #default="{ row }">{{ row.stage_before === row.stage_after ? row.stage_after : `${row.stage_before} → ${row.stage_after}` }}<el-tag v-if="row.stage_move" size="small" effect="plain" :type="row.stage_move === '升' ? 'success' : 'danger'" class="kind-tag">{{ row.stage_move }}</el-tag></template></el-table-column>
                <el-table-column label="客户分" width="110">
                  <template #default="{ row }">{{ row.raw_before }} → {{ row.raw_after ?? '—' }}<div v-if="row.weight_before !== row.weight_after" class="muted small">权重 {{ row.weight_before }} → {{ row.weight_after }}</div></template>
                </el-table-column>
                <el-table-column label="这个动作的承诺" width="110"><template #default="{ row }">{{ row.m_before }} → {{ row.m_after }} 级</template></el-table-column>
                <el-table-column label="客群判定" width="110"><template #default="{ row }">{{ row.cohort_verdict || '—' }}</template></el-table-column>
              </el-table>
            </template>
          </el-card>

          <!-- 没排上的 -->
          <el-card>
            <template #header><span class="card-title">没排上的客户和原因</span></template>
            <el-collapse>
              <el-collapse-item v-if="current.snapshot.not_chosen?.length" :title="`过了关但这次没排上（${current.snapshot.not_chosen.length}）`">
                <div v-for="b in current.snapshot.not_chosen" :key="b.action_id + b.customer_id" class="line">
                  {{ b.action_id }} → {{ b.customer_id }} {{ b.customer_name }}：{{ b.reasons.join('；') }}
                </div>
              </el-collapse-item>
              <el-collapse-item :title="`没过关（${current.snapshot.blocked?.length || 0}）`">
                <div v-for="b in current.snapshot.blocked" :key="b.action_id + b.customer_id" class="line">
                  <el-tag v-for="k in b.kinds || []" :key="k" size="small" :type="KIND_TAG[k] || 'info'" effect="plain" class="kind-tag">{{ k }}</el-tag>
                  {{ b.action_id }} → {{ b.customer_id }} {{ b.customer_name }}：{{ b.reasons.join('；') }}
                </div>
              </el-collapse-item>
              <el-collapse-item title="这次用的数据">
                <div class="line">用到 {{ current.snapshot.cutoff.visit_ids.length }} 条拜访（最近接触不晚于 {{ current.as_of }}）、{{ current.snapshot.evidence.length }} 条证据。</div>
                <div class="line" v-for="n in current.snapshot.cutoff.notes" :key="n">{{ n }}</div>
                <div class="line" v-if="current.snapshot.cutoff.without_visit.length">截至这一天还没有拜访记录的客户（这次不参与）：{{ current.snapshot.cutoff.without_visit.join('、') }}</div>
                <div class="line">客群权重：<span v-for="(w, sid) in current.snapshot.weights" :key="sid">{{ segName(String(sid)) }} {{ w }}；</span></div>
              </el-collapse-item>
            </el-collapse>
          </el-card>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import SolverTrace from '../components/SolverTrace.vue'
import { computed, defineComponent, h, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, ReplacementRequired } from '../api'
import { DIMS, md } from '../labels'
import { loadRefs, segName, store } from '../store'
import CapUsage from '../components/CapUsage.vue'
import HelpTip from '../components/HelpTip.vue'

const route = useRoute()
const router = useRouter()
const resKeys = ['days', 'budget_wan', 'person_days', 'event_cap', 'deep_cap']
// 没过关的原因分开标：缺前置、过期、待抽取、缺证据、暂停
const KIND_TAG: Record<string, string> = { 缺前置: 'warning', 过期: 'danger', 待抽取: 'info', 缺证据: 'primary', 暂停: 'danger', 执行中: 'success', 已反馈: 'success' }
const defaults = ref<any>({ goals: {}, labels: {}, resources: {} })
const list = ref<any[]>([])
const spend = ref<any>(null)
const current = ref<any>(null)
const mode = ref<'new' | 'view'>('new')
const form = reactive<any>({ as_of: '', goal: 'screen', resources: {} })
const running = ref(false)
const replay = ref<any>(null)
const replaying = ref(false)
const compareMode = ref(false)
const pair = ref<any>(null)
const explainingId = ref<number | null>(null)
const explaining = computed(() => explainingId.value !== null && explainingId.value === current.value?.id)

const items = computed<any[]>(() => current.value?.items || [])
const noteLabel = computed(() => ({ screen: '要问清楚的问题', advance: '进下一阶段还差什么', close: '离成交还差什么' } as any)[current.value?.goal] || '说明')
// 输入校验（和后端一致）：资源都是本轮硬上限，必须填；阶段天数 1–365；分析日期 2020–2100
const LIMITS: Record<string, number> = { days: 365, budget_wan: 10000, person_days: 10000, event_cap: 1000, deep_cap: 1000 }
const DAY_MIN = '2020-01-01'
const DAY_MAX = '2100-12-31'
/** 原生日期框里填了不完整的日期时，value 是空串：标成无效（不退回原日期） */
function onDateBlur(e: FocusEvent) {
  const el = e.target as HTMLInputElement
  if (el && el.validity && el.validity.badInput) form.as_of = ''
}
const errors = computed<Record<string, string>>(() => {
  const e: Record<string, string> = {}
  if (!form.as_of || !/^\d{4}-\d{2}-\d{2}$/.test(form.as_of)) e.as_of = `请填有效的分析日期（${DAY_MIN} 到 ${DAY_MAX}）`
  else if (form.as_of < DAY_MIN || form.as_of > DAY_MAX) e.as_of = `分析日期要在 ${DAY_MIN} 到 ${DAY_MAX} 之间`
  for (const k of resKeys) {
    const v = form.resources[k]
    const label = defaults.value.labels?.[k] || k
    if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) e[k] = `${label}必须填写`
    else if (k === 'days' && (v < 1 || v > LIMITS.days)) e[k] = `要在 1 到 ${LIMITS.days} 天之间`
    else if (['days', 'event_cap', 'deep_cap'].includes(k) && !Number.isInteger(v)) e[k] = '要填整数'
    else if (v < 0) e[k] = '不能是负数'
    else if (v > LIMITS[k]) e[k] = `最多 ${LIMITS[k]}`
  }
  return e
})
const hasErrors = computed(() => Object.keys(errors.value).length > 0)
function checkForm() {
  if (!hasErrors.value) return true
  ElMessage.error(Object.values(errors.value)[0])
  return false
}
const windowEnd = computed(() => (errors.value.as_of || errors.value.days ? '' : addDays(form.as_of, form.resources.days - 1)))
const latestVisit = computed(() => {
  let latest = ''
  for (const { last_contact } of store.customers) {
    if (last_contact && last_contact > latest) latest = last_contact
  }
  return latest
})
const quickDays = computed(() => {
  const eff = list.value.filter((r) => r.status === 'effective').sort((a, b) => (a.as_of < b.as_of ? 1 : -1))[0]
  if (!eff) return []
  const days = eff.resources?.days || 30
  return [{ label: `上一份生效方案 + ${days} 天（${addDays(eff.as_of, days)}）`, day: addDays(eff.as_of, days) }]
})

function addDays(d: string, n: number) {
  if (!d) return ''
  const t = new Date(d + 'T00:00:00')
  t.setDate(t.getDate() + n)
  return `${t.getFullYear()}-${String(t.getMonth() + 1).padStart(2, '0')}-${String(t.getDate()).padStart(2, '0')}`
}
const statusType = (s: string) => (s === 'effective' ? 'success' : s === 'replaced' ? 'info' : s === 'trial' ? 'danger' : 'warning')
const fmtTime = (t: string) => (t ? t.replace('T', ' ').slice(0, 16) : '')
function resText(r: any) {
  return `${r.days} 天、${r.budget_wan ?? '不限'} 万、${r.person_days ?? '不限'} 人天、活动 ${r.event_cap ?? '不限'} 场、深度项 ${r.deep_cap ?? '不限'} 次`
}

async function loadList() {
  ;[list.value, spend.value] = await Promise.all([api.get('/api/analyses'), api.get('/api/analyses/spend')])
}
async function startNew() {
  defaults.value = await api.get('/api/analyses/defaults')
  form.as_of = defaults.value.suggested_date
  mode.value = 'new'
  current.value = null
  router.replace({ path: '/analysis' })
}
async function open(id: number) {
  if (compareMode.value && current.value && id !== current.value.id) return pickCompare(id)
  current.value = await api.get(`/api/analyses/${id}`)
  mode.value = 'view'
  resetAi()
  replay.value = null
  pair.value = null
  compareMode.value = false
  if (String(route.query.id) !== String(id)) router.replace({ path: '/analysis', query: { id } })
}
async function pickCompare(id: number) {
  pair.value = await api.get(`/api/analyses/compare?a=${id}&b=${current.value.id}`)
}

async function generate(input: Record<string, unknown>) {
  const payload = JSON.parse(JSON.stringify(input))
  try {
    return await api.post('/api/analyses', payload)
  } catch (error) {
    if (!(error instanceof ReplacementRequired)) throw error
    const confirmed = await ElMessageBox.confirm(error.message, '确认替换生效方案？', {
      type: 'warning', confirmButtonText: '确认替换', cancelButtonText: '取消',
    }).catch(() => false)
    if (!confirmed) return
    return api.post('/api/analyses', { ...payload, confirm_replace: true })
  }
}

async function runAnalysis() {
  if (!checkForm()) return
  running.value = true
  let r: any
  try {
    r = await generate(form)
    if (!r) return
    await loadList()
    current.value = r
    mode.value = 'view'
    resetAi()
    router.replace({ path: '/analysis', query: { id: r.id } })
    if (r.status === 'effective') ElMessage.success('方案已生成并生效')
    else if (r.status === 'trial') ElMessage.warning('时间窗和已生效方案重叠：这次只存为试算，不生效、不计投入')
    else ElMessage.info('没有出方案，已存为诊断记录')
  } finally {
    running.value = false
  }
  explainRecord(r.id)  // 说明在后台生成，回来只更新它所属的那条记录，不动当前表单
}
/** 生成某条记录的说明：返回时只有页面还在看这条记录才更新显示 */
async function explainRecord(id: number) {
  explainingId.value = id
  try {
    const done = await api.post(`/api/analyses/${id}/explain`)
    if (mode.value === 'view' && current.value?.id === id) current.value = done
  } finally {
    if (explainingId.value === id) explainingId.value = null
  }
}
async function doReplay() {
  replaying.value = true
  try {
    replay.value = await api.post(`/api/analyses/${current.value.id}/replay`)
  } finally {
    replaying.value = false
  }
}
function explain() {
  if (current.value) explainRecord(current.value.id)
}
const simulating = ref(false)
const simProgress = ref<any>(null)
let disposed = false
onBeforeUnmount(() => { disposed = true })
async function simulatePlan() {
  if (simulating.value) return
  const id = current.value.id
  simulating.value = true
  try {
    let batch = await api.post('/api/work-items/simulate', { analysis_id: id })
    if (!batch.id) ElMessage.info(batch.state_text)
    while (!disposed && current.value?.id === id) {
      simProgress.value = batch.id ? batch : null
      if (batch.state !== 'running') {
        const updated = await api.get(`/api/analyses/${id}`)
        if (current.value?.id === id) current.value.work_items = updated.work_items
        if (!batch.extracting) break
      }
      await new Promise(resolve => window.setTimeout(resolve, 2000))
      if (disposed || current.value?.id !== id) break
      batch = await api.get(`/api/work-items/simulate/${batch.id}`)
    }
  } finally {
    simulating.value = false
  }
}

/* ---------- AI 三项：风险体检、复盘对照原话、一句话调方案（都只读，模型不可用时退回规则结果） ---------- */
const RISK_TAG: Record<string, string> = { 证据过旧: 'warning', 单一联系人: 'info', 原话与打分不符: 'danger', 前置未满足: 'warning' }
const PROGRESS_TAG: Record<string, string> = { 有进展: 'success', 退步: 'danger', 分数下降: 'warning', 未反馈: 'danger', 证据不足: 'warning', 没有变化: 'info' }
const ADJ_RES = ['budget_wan', 'person_days', 'event_cap', 'deep_cap']
const audit = ref<any>(null)
const auditing = ref(false)
const recap = ref<any>(null)
const recapping = ref(false)
const adj = ref<any>(null)
const adjText = ref('')
const adjusting = ref(false)
const showAdjForm = ref(false)
const adjForm = reactive<any>({ goal: 'screen', resources: {}, weights: {} })
function resetAi() {
  audit.value = null
  recap.value = null
  adj.value = null
  adjText.value = ''
  showAdjForm.value = false
  if (!current.value) return
  adjForm.goal = current.value.goal
  adjForm.resources = Object.fromEntries(ADJ_RES.map((k) => [k, current.value.resources[k]]))
  adjForm.weights = { ...(current.value.snapshot?.weights || {}) }
  if (current.value.previous_id) loadRecap(false)
}
async function loadAudit(ai: boolean) {
  const id = current.value.id
  auditing.value = true
  try {
    const r = await api.get(`/api/analyses/${id}/ai-review?ai=${ai}`)
    if (current.value?.id === id) audit.value = r
  } finally {
    auditing.value = false
  }
}
async function loadRecap(ai: boolean) {
  const id = current.value.id
  recapping.value = ai
  try {
    const r = await api.get(`/api/analyses/${id}/review-quotes?ai=${ai}`)
    if (current.value?.id === id) recap.value = r
  } finally {
    recapping.value = false
  }
}
async function runAdjust(byText: boolean) {
  const id = current.value.id
  adjusting.value = true
  try {
    const body = byText ? { text: adjText.value.trim() } : { goal: adjForm.goal, resources: adjForm.resources, weights: adjForm.weights }
    const r = await api.post(`/api/analyses/${id}/adjust`, body)
    if (current.value?.id !== id) return
    adj.value = r
    if (r.source === 'fallback') showAdjForm.value = true
  } finally {
    adjusting.value = false
  }
}
async function createAdjusted() {
  running.value = true
  let r: any
  try {
    r = await generate(adj.value.create)
    if (!r) return
    await loadList()
    await open(r.id)
    if (r.status === 'effective') ElMessage.success('已按调整生成方案并生效')
    else if (r.status === 'trial') ElMessage.warning('时间窗和已生效方案重叠：这次只存为试算，不生效、不计投入')
    else ElMessage.info('没有出方案，已存为诊断记录')
  } finally {
    running.value = false
  }
  explainRecord(r.id)
}

/** 对比视图：两条记录并排 */
const DiffView = defineComponent({
  props: { diff: { type: Object, required: true } },
  setup(props) {
    const line = (it: any) => `${it.action_id} ${it.action_name} → ${it.customer_id} ${it.customer_name || ''}（${it.unit_cost_wan} 万）`
    return () => {
      const d: any = props.diff
      const head = `A：第 ${d.a.id} 次 · ${d.a.as_of} · ${d.a.goal_label}（${d.a.status_text}）　B：第 ${d.b.id} 次 · ${d.b.as_of} · ${d.b.goal_label}（${d.b.status_text}）`
      const flags = [d.same_goal ? '目标相同' : '目标不同', d.same_rules ? '规则没变' : `规则变了（${d.rules.a} → ${d.rules.b}）`,
        d.weight_changes.length ? `客群权重变了：${d.weight_changes.map((w: any) => `${w.segment_id} ${w.a} → ${w.b}`).join('，')}` : '客群权重没变']
      const block = (title: string, rows: any[]) => h('div', { class: 'diff-col' }, [
        h('div', { class: 'sub' }, `${title}（${rows.length}）`),
        ...(rows.length ? rows.map((it: any) => h('div', { class: 'line' }, line(it))) : [h('div', { class: 'muted' }, '无')]),
      ])
      return h('div', [
        h('div', { class: 'muted' }, head),
        h('div', { class: 'muted', style: 'margin: 4px 0 8px' }, flags.join('；')),
        h('div', { class: 'grid-3' }, [block('B 新加的', d.added), block('B 不再排的', d.removed), block('两次都排的', d.kept)]),
        h('div', { class: 'muted', style: 'margin-top: 8px' },
          `花费 ${d.totals.a.cost_wan ?? 0} 万 → ${d.totals.b.cost_wan ?? 0} 万；客户 ${d.totals.a.customers ?? 0} 家 → ${d.totals.b.customers ?? 0} 家；` +
          d.usage.map((u: any) => `${u.label} ${u.a} → ${u.b}`).join('，')),
        d.moved.length ? h('div', { style: 'margin-top: 8px' }, [
          h('div', { class: 'sub' }, `两次之间客户的变化（${d.moved.length} 家）`),
          ...d.moved.map((m: any) => h('div', { class: 'line' },
            `${m.customer_id} ${m.name}：${m.a_stage === m.b_stage ? m.b_stage : `${m.a_stage} → ${m.b_stage}`}` +
            (m.dims.length ? `；${m.dims.map((x: any) => `${DIMS.find(dim => dim.code === x.dim)?.name ?? x.dim} ${x.a} → ${x.b}`).join('，')}` : ''))),
        ]) : null,
        d.customers_new.length ? h('div', { class: 'muted' }, `B 新出现的客户：${d.customers_new.join('、')}`) : null,
      ])
    }
  },
})

onMounted(async () => {
  await loadRefs()
  defaults.value = await api.get('/api/analyses/defaults')
  form.resources = { ...defaults.value.resources }
  form.as_of = defaults.value.suggested_date
  await loadList()
  if (route.query.id) await open(Number(route.query.id))
})
</script>

<style scoped>
.layout { display: grid; grid-template-columns: 250px 1fr; gap: 16px; align-items: start; }
.main { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.rec { padding: 8px; border-radius: 6px; cursor: pointer; border: 1px solid transparent; margin-bottom: 4px; }
.rec:hover { background: #f4f7fb; }
.rec.active { border-color: #1f6feb55; background: #eef4ff; }
.rec-head { display: flex; flex-wrap: wrap; white-space: nowrap; justify-content: space-between; align-items: center; font-size: 13px; }
.spend { margin: 4px 0 10px; }
.field-error { color: #f56c6c; font-size: 12px; display: block; }
.bad :deep(.el-input__wrapper) { box-shadow: 0 0 0 1px #f56c6c inset; }
.res-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px 16px; width: 100%; }
.window-dates { font-size: 12px; color: #526174; margin-top: 4px; line-height: 1.6; }
.res-grid label { display: flex; flex-direction: column; font-size: 12px; color: #606266; gap: 2px; }
.meta { margin-top: 6px; line-height: 1.7; }
.sub { font-weight: 600; font-size: 13px; margin-bottom: 4px; }
.reasons { margin: 0; padding-left: 18px; font-size: 13px; }
.kind-tag { margin-right: 4px; }
.dispatch { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; font-size: 13px; margin: 6px 0; }
.quota { border-collapse: collapse; font-size: 12px; width: 100%; }
.quota th, .quota td { border: 1px solid #ebeef5; padding: 3px 6px; text-align: right; }
.quota th:first-child, .quota td:first-child { text-align: left; }
.quota tr.over td:first-child { color: #d03050; font-weight: 600; }
.red { color: #d03050; }
.small { font-size: 12px; }
.line { font-size: 13px; margin: 3px 0; }
.adj-form { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: center; font-size: 13px; margin-bottom: 8px; padding: 8px; background: #f7f9fc; border-radius: 6px; }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.line.added { color: #18a058; font-weight: 600; }
.line.removed { color: #d03050; text-decoration: line-through; }
.ai-line { margin-top: 4px; font-size: 12px; color: #1f6feb; }
.ai-box { background: #f7f9fc; border: 1px solid #e4ecf7; border-radius: 6px; padding: 10px 14px; }
:deep(.diff-col) { min-width: 0; }

@media(max-width:1100px){.grid-2{grid-template-columns:1fr}.layout{grid-template-columns:210px minmax(0,1fr)}}
@media(max-width:800px){.layout{grid-template-columns:minmax(0,1fr)}.side{max-height:230px;overflow:auto}.grid-2{grid-template-columns:1fr}.quota{font-size:10px}.quota th,.quota td{padding:4px}.meta{overflow-wrap:anywhere}.main :deep(.el-tag){max-width:100%;white-space:normal;height:auto;line-height:1.7}.main :deep(.el-card__body){padding:15px}}
</style>
