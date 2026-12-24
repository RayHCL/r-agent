export const fileToolNames = new Set(['list_files', 'read_file', 'search_text', 'ocr_file']);

const reasons = new Map([
  ['sandbox_repeated_failure', '沙箱连续两次不可用，已停止后续调用。请检查沙箱服务后重试。'],
  ['tool_no_progress', '同一工具连续三次调用没有进展，已停止重复尝试。'],
  ['tool_limit_exceeded', '本批工具调用超出剩余次数，整批均未执行。可在运行设置中调整上限。'],
  ['token_limit_exceeded', '剩余 Token 预算不足，已停止运行。可缩小任务范围或提高累计上限。'],
  ['time_limit_exceeded', '已达到执行时长上限，运行已停止。请查看执行轨迹确认工具结果。'],
]);

export function stopReason(code?: string) {
  return code ? reasons.get(code) : undefined;
}

export function fileResultNote(outcomes: { name: string; status: string; path?: string }[]) {
  const files = outcomes.filter(item => fileToolNames.has(item.name));
  const reads = files.filter(item => item.name === 'read_file' || item.name === 'ocr_file');
  const successful = reads.filter(item => item.status === 'success');
  const failed = reads.some(item => item.status !== 'success'
    && !(item.path && successful.some(done => done.path === item.path)));
  if (failed && !successful.length) return '本次未成功读取文件内容，请核实回答中的文件信息。';
  if (failed) return '部分文件未能读取，请查看执行轨迹核实回答依据。';
  if (!reads.length && files.length && files.every(item => item.status !== 'success')) {
    return '本次文件工具均未成功，回答缺少本次文件查询结果。';
  }
}
