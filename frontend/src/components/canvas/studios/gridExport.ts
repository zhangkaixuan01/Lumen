export interface GridExport {
  completed: number[];
  failed: number[];
  unconfirmed: number[];
  error?: string;
}

export function gridExportMessage(result: GridExport, total: number): string {
  return [
    '已完成 ' + result.completed.length + '/' + total,
    result.failed.length ? '失败 #' + result.failed.join('、#') : '',
    result.unconfirmed.length ? '待核对 #' + result.unconfirmed.join('、#') + '（请先查看画布，避免重复创建）' : '',
    result.error,
  ].filter(Boolean).join(' · ');
}

// Upload errors can be retried. Once a node has been added an ambiguous
// create/edge acknowledgement must not result in a second copy.
export async function exportGrid<T extends { row: number; col: number }>(
  dimension: number,
  slices: T[],
  previous: GridExport | null,
  active: () => boolean,
  save: (slice: T, number: number, created: () => void) => Promise<string | undefined>,
): Promise<GridExport | undefined> {
  const result: GridExport = {
    completed: [...previous?.completed ?? []],
    failed: [],
    unconfirmed: [...previous?.unconfirmed ?? []],
  };
  for (const slice of slices) {
    const number = slice.row * dimension + slice.col + 1;
    if (previous && !previous.failed.includes(number)) continue;
    if (!active()) return;
    let created = false;
    try {
      const id = await save(slice, number, () => { created = true; });
      if (!id) throw new Error('未收到画布节点确认');
      result.completed.push(number);
    } catch (error) {
      if (!active()) return;
      (created ? result.unconfirmed : result.failed).push(number);
      result.error ??= error instanceof Error ? error.message : '图片导出失败';
    }
  }
  return active() ? result : undefined;
}
