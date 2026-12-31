import { computed, ref, type Ref } from 'vue';
import { callApi, failure, type Profile } from '@/api/jiecha';

const keys = ['name', 'nicknames', 'gender'] as const;
type Identity = Pick<Profile['fields'], (typeof keys)[number]>;

// 自动性别即使有推断值，写入请求中也要与同值的手动确认区分。
const choice = (p: Profile) => (p.fixed.includes('gender') ? p.fields.gender : '');

export function useIdentitySave(
  group: string,
  doc: Ref<Profile | undefined>,
  draft: Ref<Profile['fields']>,
  genderChoice: Ref<string>,
  accepted: (p: Profile) => void,
) {
  const saving = ref(false);
  const error = ref('');
  const saved = ref(false);
  let running: Promise<boolean> | undefined;
  let queued = false;

  const read = (): Identity => ({
    name: (draft.value.name ?? '').trim(),
    nicknames: (draft.value.nicknames ?? '').trim(),
    gender: genderChoice.value,
  });

  const changed = computed(() => {
    const p = doc.value;
    if (!p || p.preview) return {};
    const input = read();
    const patch: Partial<Identity> = {};
    for (const k of keys) {
      if (input[k] !== (k === 'gender' ? choice(p) : p.fields[k])) patch[k] = input[k];
    }
    return patch;
  });

  const dirty = computed(() => Object.keys(changed.value).length > 0);

  function clear() {
    error.value = '';
    saved.value = false;
  }

  async function drain(): Promise<boolean> {
    saving.value = true;
    clear();
    try {
      while (queued) {
        queued = false;
        const p = doc.value!;
        const changes: Partial<Identity> = changed.value;
        if (!Object.keys(changes).length) continue;
        const next = await callApi<Profile>('save', group, {
          person: p.person_id,
          version: p.version,
          changes,
        });
        const current = read();
        for (const k of keys) {
          if (changes[k] === current[k]) draft.value[k] = next.fields[k];
        }
        accepted(next);
        saved.value = true;
      }
      return true;
    } catch (e) {
      error.value = failure(e);
      return false;
    } finally {
      saving.value = false;
      running = undefined;
    }
  }

  function flush(): Promise<boolean> {
    if (!doc.value || doc.value.preview) return Promise.resolve(true);
    if (!running && !dirty.value) {
      if (error.value) clear();
      return Promise.resolve(true);
    }
    queued = true;
    running ??= drain();
    return running;
  }

  return { saving, error, saved, dirty, flush, clear };
}
