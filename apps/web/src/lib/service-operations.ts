// Older Agents reported the container name in the service field. Only map
// legacy names when the project's configured services identify one match.
export function resolveServiceName(reported: string, appServices: string[]): string {
  if (appServices.includes(reported)) return reported;
  const matches = appServices.filter((service) => {
    const escaped = service.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`(?:-|_)${escaped}(?:-|_)\\d+$`).test(reported);
  });
  return matches.length === 1 ? matches[0] : reported;
}

export function serviceOperationError(message?: string): string {
  if (message === 'services must be a subset of app_services for app scope') {
    return '所选服务不在项目允许操作的应用服务列表中，请刷新页面并检查项目的 Application Services 配置。';
  }
  return message || '停止服务失败，请稍后重试。';
}
