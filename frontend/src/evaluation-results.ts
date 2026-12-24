import judge from '../../evaluations/qwen36-q4km/results/judge-summary.json';
import repairBefore from '../../evaluations/qwen36-q4km/results/repair-bf16/scores.json';
import repairAfter from '../../evaluations/qwen36-q4km/results/repair-q4_k_m/scores.json';
import rules from '../../evaluations/qwen36-q4km/results/rules.json';
import run from '../../evaluations/qwen36-q4km/results/run-config.json';
import savedComparison from '../../evaluations/gemma4-qwen36/results/comparison-summary.json';
import type { EvaluationDirection, EvaluationKind } from './api';

interface Metric {
  name: string;
  definition?: string;
  before: string;
  after: string;
  change: string;
}

export function savedMetricDirection(change: string): EvaluationDirection | null {
  const value = Number.parseFloat(change.replace(/[−－]/g, '-').replaceAll(',', ''));
  return Number.isNaN(value) ? null : value > 0 ? 'higher' : value < 0 ? 'lower' : 'equal';
}

interface MetricGroup {
  name: string;
  metrics: readonly Metric[];
}

interface EvaluationReport {
  id: EvaluationKind;
  name: string;
  method: string;
  summary: string;
  counts: ReadonlyArray<{ label: string; value: string }>;
  groups: readonly MetricGroup[];
  note: string;
}

const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 });
const scoreNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 });
const dash = '—';

type Fraction = readonly [numerator: number, denominator: number];

function fractionText([numerator, denominator]: Fraction): string {
  return denominator ? `${numerator}/${denominator}` : dash;
}

function rateChange(before: number, after: number): string {
  const points = (after - before) * 100;
  return `${points > 0 ? '+' : ''}${number.format(points)} 个百分点`;
}

function fractionMetric(name: string, [before, after]: readonly [Fraction, Fraction], definition?: string): Metric {
  return {
    name, definition, before: fractionText(before), after: fractionText(after),
    change: before[1] && after[1] ? rateChange(before[0] / before[1], after[0] / after[1]) : dash,
  };
}

function rateMetric(name: string, before: number | null, after: number | null, definition?: string): Metric {
  return {
    name,
    definition,
    before: before === null ? dash : `${number.format(before * 100)}%`,
    after: after === null ? dash : `${number.format(after * 100)}%`,
    change: before === null || after === null ? dash : rateChange(before, after),
  };
}

function numericMetric(
  name: string, before: number, after: number, options: { unit?: string; definition?: string; precision?: Intl.NumberFormat } = {},
): Metric {
  const { unit = '', definition, precision = number } = options;
  const diff = after - before;
  return {
    name, definition, before: `${precision.format(before)}${unit}`, after: `${precision.format(after)}${unit}`,
    change: `${diff > 0 ? '+' : ''}${precision.format(diff)}${unit}`,
  };
}

type CostKey = keyof typeof rules.bf16.costs;

function costGroup(...keys: CostKey[]): MetricGroup {
  function totals(model: typeof rules.bf16 | typeof rules.q4_k_m) {
    return keys.reduce((total, key) => ({
      seconds: total.seconds + model.costs[key].request_seconds_sum,
      input: total.input + model.costs[key].prompt_tokens,
      output: total.output + model.costs[key].completion_tokens,
    }), { seconds: 0, input: 0, output: 0 });
  }

  const before = totals(rules.bf16);
  const after = totals(rules.q4_k_m);
  return {
    name: '运行开销',
    metrics: [
      numericMetric('请求耗时合计', before.seconds, after.seconds, { unit: ' 秒', definition: '累加已保存回答的请求耗时，包含并发重叠。' }),
      numericMetric('输入 token', before.input, after.input, { definition: '仅计入已保存回答。' }),
      numericMetric('输出 token', before.output, after.output, { definition: '仅计入已保存回答。' }),
    ],
  };
}

export const evaluationModelPair = {
  source: run.models.bf16.path,
  output: run.models.q4_k_m.path,
};

const beforeExtraction = rules.bf16.extraction.metrics;
const afterExtraction = rules.q4_k_m.extraction.metrics;
const extractionExact = fractionMetric('整题准确率', [
  [beforeExtraction.exact, beforeExtraction.n], [afterExtraction.exact, afterExtraction.n],
], '严格 JSON 可解析且所有字段正确的题数 / 已判定题数');

const beforeQuestions = rules.bf16.qa_standard;
const afterQuestions = rules.q4_k_m.qa_standard;
const standardAccuracy = fractionMetric('准确率', [
  [beforeQuestions.correct, beforeQuestions.n], [afterQuestions.correct, afterQuestions.n],
], '答对题数 / 标准答案题数');
const { win, tie, loss } = judge.q4_k_m_win_tie_loss;
const beforeBlind = judge.mean_scores.bf16;
const afterBlind = judge.mean_scores.q4_k_m;
const judgeModel = judge.judge.split(',')[0];

const testPhases = ['fail_to_pass', 'pass_to_pass'] as const;
type TestPhase = typeof testPhases[number];
type RepairTest = { name: string; status: string };
type RepairCase = {
  id: string;
  status: string;
  patch_applied: boolean;
  expected_tests: Record<TestPhase, number>;
} & Partial<Record<TestPhase, readonly RepairTest[]>>;

function summarizeRepair(cases: readonly RepairCase[]) {
  const count = (status: string) => cases.filter(item => item.status === status).length;
  const applied = cases.filter(item => item.patch_applied).length;
  function tests(phase: TestPhase): Fraction {
    return [
      cases.reduce((total, item) => total + (item[phase]?.filter(test => test.status === 'passed').length ?? 0), 0),
      cases.reduce((total, item) => total + item.expected_tests[phase], 0),
    ];
  }

  return {
    solved: [count('solved'), cases.length] as Fraction,
    repairTests: tests('fail_to_pass'),
    regressionTests: tests('pass_to_pass'),
    patches: [applied, applied + count('patch_failed')] as Fraction,
    patchFailed: count('patch_failed'),
    testFailed: count('test_failed'),
    testTimeout: count('timeout'),
    environmentFailed: count('environment_error'),
    truncated: count('truncated'),
  };
}

const beforeRepairs = summarizeRepair(repairBefore.cases);
const afterRepairs = summarizeRepair(repairAfter.cases);
const solveRate = fractionMetric('整题解决率', [beforeRepairs.solved, afterRepairs.solved],
  '补丁应用成功且全部测试通过的题数 / 题集总题数');
const repairById = new Map<string, RepairCase>(repairAfter.cases.map(item => [item.id, item]));
const truncatedThenSolved = repairBefore.cases.filter(item =>
  item.status === 'truncated' && repairById.get(item.id)?.status === 'solved');

function countRegressedTests(before: readonly RepairCase[]): number {
  let regressed = 0;
  for (const item of before) {
    const after = repairById.get(item.id);
    for (const phase of testPhases) {
      const afterTests = after?.[phase] ?? [];
      regressed += (item[phase] ?? []).filter(test => test.status === 'passed' &&
        afterTests.some(next => next.name === test.name && next.status === 'failed')).length;
    }
  }
  return regressed;
}

function recoveredRepairRequests(model: keyof typeof run.runs): number {
  const attempts = run.runs[model];
  const timedOut = new Set(attempts.flatMap(attempt => attempt.timeouts));
  const resumed = new Set(attempts.flatMap(attempt => 'resumed_ids' in attempt ? attempt.resumed_ids : []));
  return repairBefore.cases.filter(item => timedOut.has(item.id) && resumed.has(item.id)).length;
}

export const evaluationReports: readonly EvaluationReport[] = [
  {
    id: 'extraction',
    name: '结构化提取',
    method: '规则与字段校验',
    summary: `${extractionExact.before} → ${extractionExact.after}`,
    counts: [{ label: '自编题集', value: `${beforeExtraction.n} 题` }],
    groups: [
      {
        name: '格式与字段质量',
        metrics: [
          extractionExact,
          fractionMetric('JSON 解析率', [
            [beforeExtraction.parsed, beforeExtraction.n], [afterExtraction.parsed, afterExtraction.n],
          ], '可严格解析为 JSON 对象的回答数 / 已判定题数'),
          rateMetric('字段精确率', beforeExtraction.precision, afterExtraction.precision, '正确字段数 / 可解析输出字段数'),
          rateMetric('字段召回率', beforeExtraction.recall, afterExtraction.recall, '正确字段数 / 必需字段数'),
          rateMetric('字段 F1', beforeExtraction.f1, afterExtraction.f1),
        ],
      },
      costGroup('extraction'),
    ],
    note: 'Q4_K_M 的 EXT-08 给 JSON 加了 Markdown 围栏，严格解析判为失败。去掉围栏后，五个字段和值全部正确。',
  },
  {
    id: 'question-answering',
    name: '中文问答',
    method: '规则判分与换序盲评',
    summary: `标准题 ${standardAccuracy.before} → ${standardAccuracy.after}`,
    counts: [
      { label: '标准题', value: `${beforeQuestions.n} 题` },
      { label: '开放题', value: `${judge.cases} 题` },
      { label: '双序判分覆盖', value: fractionText([judge.reviewed_in_both_orders, judge.cases]) },
      { label: '胜平负结论一致', value: fractionText([judge.agree_on_winner_or_tie, judge.reviewed_in_both_orders]) },
      { label: '待复核分歧', value: `${judge.needs_review.length} 题` },
    ],
    groups: [
      { name: '标准答案题', metrics: [standardAccuracy] },
      {
        name: '开放题盲评',
        metrics: [
          { name: '胜 / 平 / 负', before: `${loss} / ${tie} / ${win}`, after: `${win} / ${tie} / ${loss}`, change: dash },
          numericMetric('平均正确性', beforeBlind.correctness, afterBlind.correctness, {
            precision: scoreNumber, definition: `满分 ${judge.scale_max_per_dimension}，两序评分取平均。`,
          }),
          numericMetric('平均完整性', beforeBlind.completeness, afterBlind.completeness, {
            precision: scoreNumber, definition: `满分 ${judge.scale_max_per_dimension}，两序评分取平均。`,
          }),
        ],
      },
      costGroup('qa_standard', 'qa_open'),
    ],
    note: `开放题由两个独立 ${judgeModel} 上下文按 ${judge.rubric} 换序盲评，正确性与完整性相加决定胜平负。`,
  },
  {
    id: 'code-repair',
    name: '代码修复',
    method: '真实 Git 补丁与仓库测试',
    summary: `${solveRate.before} → ${solveRate.after}`,
    counts: [
      { label: '单文件仓库题', value: `${beforeRepairs.solved[1]} 题` },
      { label: '预定修复测试', value: `${beforeRepairs.repairTests[1]} 项` },
      { label: '预定回归测试', value: `${beforeRepairs.regressionTests[1]} 项` },
      { label: '两版均执行的测试中回退', value: `${countRegressedTests(repairBefore.cases)} 项` },
    ],
    groups: [
      {
        name: '修复质量',
        metrics: [
          solveRate,
          fractionMetric('修复测试通过率', [beforeRepairs.repairTests, afterRepairs.repairTests], '通过数 / 预定执行数'),
          fractionMetric('回归测试通过率', [beforeRepairs.regressionTests, afterRepairs.regressionTests], '通过数 / 预定执行数'),
          fractionMetric('补丁应用成功率', [beforeRepairs.patches, afterRepairs.patches], '成功应用题数 / 尝试应用题数'),
        ],
      },
      {
        name: '失败与补跑',
        metrics: [
          numericMetric('截断题数', beforeRepairs.truncated, afterRepairs.truncated, {
            definition: `触及 ${run.chat.max_tokens.code_repair} token 输出上限，未运行测试。`,
          }),
          numericMetric('测试失败题数', beforeRepairs.testFailed, afterRepairs.testFailed),
          numericMetric('补丁应用失败题数', beforeRepairs.patchFailed, afterRepairs.patchFailed),
          numericMetric('测试执行超时题数', beforeRepairs.testTimeout, afterRepairs.testTimeout),
          numericMetric('测试环境失败题数', beforeRepairs.environmentFailed, afterRepairs.environmentFailed),
          numericMetric('HTTP 等待超时后补跑题数', recoveredRepairRequests('bf16'), recoveredRepairRequests('q4_k_m')),
        ],
      },
      costGroup('code_repair'),
    ],
    note: `Q4_K_M 多通过的题均是 BF16 输出截断的题（${truncatedThenSolved.map(item => item.id).join('、')}）。两版均未修好 fix-compact。`,
  },
];

const { gemma4_12b: gemma, qwen36_35b: qwen } = savedComparison.models;

// Keep these two measured arms in their report order. They use the historical protocol.
export const savedSuiteMetrics: Record<EvaluationKind, Metric[]> = {
  extraction: [
    fractionMetric('整题准确率', [[gemma.extraction.exact, gemma.extraction.n], [qwen.extraction.exact, qwen.extraction.n]]),
    fractionMetric('严格 JSON 解析', [[gemma.extraction.parsed, gemma.extraction.n], [qwen.extraction.parsed, qwen.extraction.n]]),
    rateMetric('字段 F1', gemma.extraction.f1, qwen.extraction.f1),
  ],
  'question-answering': [
    fractionMetric('标准题准确率', [[gemma.qa_standard.correct, gemma.qa_standard.n], [qwen.qa_standard.correct, qwen.qa_standard.n]]),
    numericMetric('开放题正确性 / 2', gemma.qa_open.correctness, qwen.qa_open.correctness, { precision: scoreNumber }),
    numericMetric('开放题完整性 / 2', gemma.qa_open.completeness, qwen.qa_open.completeness, { precision: scoreNumber }),
  ],
  'code-repair': [
    fractionMetric('整题解决', [[gemma.code_repair.solved, gemma.code_repair.n], [qwen.code_repair.solved, qwen.code_repair.n]]),
    fractionMetric('修复测试通过 / 计划', [
      [gemma.code_repair.tests.fail_to_pass.passed, gemma.code_repair.tests.fail_to_pass.expected],
      [qwen.code_repair.tests.fail_to_pass.passed, qwen.code_repair.tests.fail_to_pass.expected],
    ]),
    fractionMetric('回归测试通过 / 计划', [
      [gemma.code_repair.tests.pass_to_pass.passed, gemma.code_repair.tests.pass_to_pass.expected],
      [qwen.code_repair.tests.pass_to_pass.passed, qwen.code_repair.tests.pass_to_pass.expected],
    ]),
  ],
};
