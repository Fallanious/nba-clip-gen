import type { ProcessJob } from './types';

export function latestUpload(jobs: ProcessJob[], name?: string) {
  return jobs.filter(j => j.kind === 'Upload' && j.label === name)
    .sort((a, b) => (b.started_at ?? 0) - (a.started_at ?? 0))[0];
}
