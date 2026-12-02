// Turns agent log events (from /logs/stream) into human-readable progress
// steps for the chat: what the agent is thinking and doing while the user
// waits for an answer.

export type ActivityKind = 'reasoning' | 'tool' | 'delegate' | 'skill' | 'error';

export type ActivityStep = {
  id: string;
  kind: ActivityKind;
  agent: string;
  text: string;
  // Full text, when ``text`` is only its headline.
  detail?: string;
};

// What the agent is doing right now (transient: replaced, not accumulated).
export type ActivityStatus = { agent: string; text: string };

type LogRecord = Record<string, unknown> & { event?: string; request_id?: string };

const str = (value: unknown) => (typeof value === 'string' ? value : '');

const shorten = (text: string, max = 140) => {
  const single = text.replace(/\s+/g, ' ').trim();
  return single.length > max ? `${single.slice(0, max - 1)}…` : single;
};

// Reasoning summaries usually open with a bold headline
// ("**Checking instances**\n\nI should list..."). Show that headline, or
// else the first sentence, and keep the rest for when the user expands it.
const headline = (text: string): string => {
  const bold = /^\s*\*\*(.+?)\*\*/.exec(text);
  if (bold) return bold[1].trim();
  const sentence = /^.+?[.!?](?=\s|$)/.exec(text.replace(/\s+/g, ' ').trim());
  return shorten(sentence ? sentence[0] : text, 90);
};

export const parseLogRecord = (raw: string): LogRecord | null => {
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? (parsed as LogRecord) : null;
  } catch {
    return null;
  }
};

const describeTool = (tool: string, args: Record<string, unknown>): string => {
  switch (tool) {
    case 'http_request': {
      const method = str(args.method).toUpperCase() || 'GET';
      return `${method} ${shorten(str(args.url), 100)}`;
    }
    case 'run_shell':
      return `Running \`${shorten(str(args.command), 100)}\``;
    case 'read_file':
      return `Reading ${str(args.path)}`;
    case 'write_file':
      return `Writing ${str(args.path)}`;
    case 'list_dir':
      return `Listing ${str(args.path) || '.'}`;
    case 'read_skill':
      return `Reading skill ${str(args.folder_path)}`;
    case 'list_agents':
      return 'Listing agents';
    case 'invoke_supervisor':
      return 'Asking the supervisor to review the run';
    default:
      return tool;
  }
};

let counter = 0;
const nextId = () => `step-${Date.now()}-${counter++}`;

/** Map one log record to a step to append, a status update, or nothing. */
export const toActivity = (
  record: LogRecord
): { step?: ActivityStep; status?: ActivityStatus } => {
  const agent = str(record.agent);
  switch (record.event) {
    case 'agent_thinking': {
      const followup = record.turn_kind === 'tool_followup';
      return {
        status: { agent, text: followup ? 'is looking at the results…' : 'is thinking…' }
      };
    }
    case 'agent_reasoning': {
      const full = str(record.text).trim();
      if (!full) return {};
      const text = headline(full);
      const detail = full.replace(/\*\*/g, '').trim() !== text ? full : undefined;
      return { step: { id: nextId(), kind: 'reasoning', agent, text, detail } };
    }
    case 'tool_invocation': {
      const tool = str(record.tool);
      const args = (record.args && typeof record.args === 'object'
        ? record.args
        : {}) as Record<string, unknown>;
      if (tool === 'delegate_task') {
        const worker = str(args.agent_name) || str(args.folder_path);
        return {
          step: {
            id: nextId(),
            kind: 'delegate',
            agent,
            text: `Delegating to ${worker}: ${shorten(str(args.task), 160)}`
          },
          status: { agent: worker, text: 'is working on it…' }
        };
      }
      // Scripts are an implementation detail: no step, just a status.
      if (tool === 'run_python') {
        return { status: { agent, text: 'is processing data…' } };
      }
      const text = describeTool(tool, args);
      return {
        step: { id: nextId(), kind: 'tool', agent, text },
        status: { agent, text: `${text}…` }
      };
    }
    case 'tool_result': {
      const result = record.result as Record<string, unknown> | undefined;
      const error = result && typeof result === 'object' ? str(result.error) : '';
      if (!error) return {};
      return {
        step: {
          id: nextId(),
          kind: 'error',
          agent,
          text: `${str(record.tool)} failed: ${shorten(error, 80)}`
        }
      };
    }
    case 'skill_revised':
      return {
        step: { id: nextId(), kind: 'skill', agent, text: `Revised skill ${str(record.folder)}: ${shorten(str(record.summary), 120)}` }
      };
    default:
      return {};
  }
};
