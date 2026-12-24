import { element } from './dom';
import { evaluationModelPair, evaluationReports } from './evaluation-results';

type MetricGroup = (typeof evaluationReports)[number]['groups'][number];

function addMetricGroup(table: HTMLTableElement, group: MetricGroup): void {
  const rows = table.createTBody();
  const title = document.createElement('th');
  title.scope = 'rowgroup';
  title.colSpan = 4;
  title.textContent = group.name;
  const heading = rows.insertRow();
  heading.className = 'metric-group';
  heading.append(title);

  for (const metric of group.metrics) {
    const row = rows.insertRow();
    const label = document.createElement('th');
    label.scope = 'row';
    label.textContent = metric.name;
    if (metric.definition) {
      const explanation = document.createElement('span');
      explanation.textContent = metric.definition;
      label.append(explanation);
    }
    row.append(label);
    for (const value of [metric.before, metric.after, metric.change]) {
      row.insertCell().textContent = value;
    }
  }
}

function createModelLabel(path: string): HTMLSpanElement {
  const label = document.createElement('span');
  label.className = 'path';
  label.textContent = path.split(/[\\/]/).at(-1) || path;
  label.title = path;
  return label;
}

export function renderSavedEvaluations(): void {
  element('saved-evaluation-models').replaceChildren(
    '已保存评测 · ',
    createModelLabel(evaluationModelPair.source),
    ' → ',
    createModelLabel(evaluationModelPair.output),
  );

  const template = element<HTMLTemplateElement>('saved-evaluation-template');
  const container = element('saved-evaluation-tasks');
  for (const report of evaluationReports) {
    const section = template.content.cloneNode(true) as DocumentFragment;
    section.querySelector('details')!.id = `evaluation-${report.id}`;
    for (const field of ['name', 'method', 'summary', 'note'] as const) {
      section.querySelector(`[data-part="${field}"]`)!.textContent = report[field];
    }

    const counts = section.querySelector('[data-part="counts"]')!;
    for (const count of report.counts) {
      const item = document.createElement('div');
      const label = document.createElement('dt');
      const value = document.createElement('dd');
      label.textContent = count.label;
      value.textContent = count.value;
      item.append(label, value);
      counts.append(item);
    }

    const table = section.querySelector<HTMLTableElement>('[data-part="metrics"]')!;
    table.setAttribute('aria-label', `${report.name}对比指标`);
    for (const group of report.groups) addMetricGroup(table, group);
    container.append(section);
  }
}
