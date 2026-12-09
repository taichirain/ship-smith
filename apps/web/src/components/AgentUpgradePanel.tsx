'use client';

import { useEffect, useState } from 'react';
import { api } from '@/lib/api';

type UpgradeInfo = {
  available: boolean; supported: boolean; current_version?: string;
  active_task_id?: number | null;
  release?: { version: string }; message?: string;
};

export default function AgentUpgradePanel({ projectId }: { projectId: number }) {
  const [info, setInfo] = useState<UpgradeInfo | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [taskId, setTaskId] = useState<number | null>(null);
  const [message, setMessage] = useState('');
  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try {
        const next = await api.getAgentUpgrade(projectId);
        if (active) {
          setInfo(next);
          if (next.active_task_id && !taskId) {
            setTaskId(next.active_task_id); setBusy(true);
            setMessage('升级任务执行中，等待 Agent 重启并确认版本…');
          }
        }
        if (taskId) {
          const task = await api.getDeployment(taskId);
          if (active && !['queued', 'running'].includes(task.status)) {
            setBusy(false);
            setTaskId(null);
            if (task.status === 'success') setMessage('升级完成，已确认 Agent 重启后的版本。');
            else setError('升级失败，请查看任务日志或 Agent 服务日志。');
          }
        }
      } catch (err: any) {
        if (active) setError(err.message || '无法读取 Agent 升级状态');
      }
    };
    refresh();
    const timer = setInterval(refresh, 5000);
    return () => { active = false; clearInterval(timer); };
  }, [projectId, taskId]);

  const normalize = (version?: string) => version?.toLowerCase().replace(/[-_]/g, '.');
  const current = info?.available && normalize(info.current_version) === normalize(info.release?.version);
  async function upgrade() {
    setBusy(true); setError(''); setMessage('');
    try {
      const result = await api.upgradeAgent(projectId);
      setTaskId(result.deployment_id);
      setMessage(`正在安装 v${result.version}，等待 Agent 重启并确认版本…`);
    } catch (err: any) {
      setError(err.message || '无法提交 Agent 升级'); setBusy(false);
    }
  }
  return (
    <div className="mt-3 p-3 rounded-md border border-gray-200 space-y-2">
      <p className="text-sm font-medium">Agent 一键升级</p>
      {info?.release && <p className="text-xs text-gray-600">当前提供的发行包：v{info.release.version}</p>}
      {current && <p className="text-xs text-green-700">已安装当前发行包。</p>}
      {info?.message && <p className="text-xs text-gray-600">{info.message}</p>}
      <p className="text-xs text-gray-500">校验安装包后更新并重启 Agent，应用容器保持运行。共享安装环境中的其他 Agent 实例需分别升级以加载新版本。</p>
      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
      {message && <p role="status" className="text-sm text-gray-700">{message}</p>}
      <button className="btn btn-secondary" onClick={upgrade}
        disabled={busy || !info?.available || !info.supported || !!current}>
        {busy ? '升级中…' : '一键升级 Agent'}
      </button>
      {taskId && <a className="ml-3 text-sm text-primary-600" href={`/deployments/${taskId}`}>查看升级任务 #{taskId}</a>}
    </div>
  );
}
