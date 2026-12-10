"""Explicit node-local whitebox observations, recorded before executable work."""
import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
import re

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from .contracts import StoreUnavailable
from .evaluation_receipt import public_receipt
from .journal import Event, Journal, RunContext


# In addition to host-declared opaque values, protect common labelled credentials in
# textual feedback. Keep the surrounding text (and line boundaries) intact.
# For a header, the scheme and all of its parameters are a single value, not
# whitespace-delimited credentials. For a quoted field stop at its closing quote.
# Only a JSON string field may span lines between its key, colon and quoted value.
_JSON_STRING_SEPARATOR = r'"[ \t\r\n]*:[ \t\r\n]*(?=")'
_AUTHORIZATION = re.compile(
    rf'''(?ix)(\bauthorization\b(?:{_JSON_STRING_SEPARATOR}|["']?[ \t]*[:=][ \t]*))'''
    r'''(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\r\n]*)''')
_CREDENTIAL_NAME = r'(?:[\w-]*api[_-]?key|[\w-]*token|[\w-]*password|[\w-]*secret)'
_CREDENTIAL_KEY = re.compile(rf'(?i)\b(?:authorization|{_CREDENTIAL_NAME})\Z')
_CREDENTIAL = re.compile(
    rf'''(?ix)(\b{_CREDENTIAL_NAME}\b'''
    rf'''(?:{_JSON_STRING_SEPARATOR}|["']?[^\S\r\n]*[:=][^\S\r\n]*)(?:(?:bearer|basic)[^\S\r\n]+)?)'''
    r'''(\[REDACTED\]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)''')
_BEARER = re.compile(r'(?i)(\bbearer[ \t]+)[\w.~+/=-]+')
_PLAN = re.compile(r'(?im)^[ \t]*(?:plan|计划)[ \t]*[:：]\s*(\S[^\r\n]*)')


def _text_parts(message: BaseMessage) -> Iterator[str]:
    if isinstance(message.content, str):
        yield message.content
    else:
        for block in message.content:
            if isinstance(block, str):
                yield block
            elif block.get('type') in ('text', 'text-plain') and isinstance(block.get('text'), str):
                yield block['text']
            elif (isinstance(message, ToolMessage) and block.get('type') == 'file'
                  and block.get('source_type') == 'text' and isinstance(block.get('url'), str)):
                # LangChain v0 stores *inline text* in this field; generation normalizes it
                # to text-plain.text. Never resolve references or decode attachments.
                yield block['url']


@dataclass(frozen=True, repr=False)
class EvidenceRedactor:
    sensitive_values: tuple[str, ...]

    @staticmethod
    def is_credential_key(key: str) -> bool:
        return _CREDENTIAL_KEY.search(key) is not None

    def text(self, text: str) -> str:
        def mask(match: re.Match) -> str:
            # Preserve sentence punctuation after a bare value in an error message.
            suffix = '.' if match[0].endswith('.') else ''
            return match[1] + '[REDACTED]' + suffix

        for value in sorted(self.sensitive_values, key=len, reverse=True):
            if value:
                text = text.replace(value, '[REDACTED]')
        text = _AUTHORIZATION.sub(r'\g<1>[REDACTED]', text)
        return _BEARER.sub(mask, _CREDENTIAL.sub(mask, text))

    def call_ref(self, ref: str | None) -> str | None:
        if ref is not None and self.text(ref) != ref:
            # Preserve distinct correlations even if two IDs contain credentials.
            return 'redacted:' + sha256(ref.encode()).hexdigest()
        return ref


    def public_text(self, text):
        """Project structured message text before persisting whitebox evidence."""
        try:
            return public_receipt(text, self)
        except (RecursionError, ValueError):
            return '[REDACTED]'

    def value(self, value, *, structured_text=False):
        """Project JSON data recursively; credential labels and literal secrets stay private."""
        if isinstance(value, str):
            return self.public_text(value) if structured_text else self.text(value)
        if isinstance(value, dict):
            return {
                self.text(str(key)): ('[REDACTED]' if self.is_credential_key(str(key))
                                      else self.value(item, structured_text=structured_text))
                for key, item in value.items() if key not in ('reasoning_content', 'reasoning', 'thinking')
            }
        if isinstance(value, (list, tuple)):
            return [self.value(item, structured_text=structured_text) for item in value
                    if not isinstance(item, dict) or item.get('type') not in ('reasoning', 'thinking', 'redacted_thinking')]
        if value is None or type(value) in (bool, int, float):
            return value
        raise TypeError('whitebox evidence must contain JSON values')


def _message_texts(message):
    """Read text blocks from the JSON message representation without resolving media."""
    data = message.get('data', message)
    content = data.get('content', '')
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                yield block
            elif isinstance(block, dict) and block.get('type') in ('text', 'text-plain'):
                if isinstance(block.get('text'), str):
                    yield block['text']
            elif (isinstance(block, dict) and block.get('type') == 'file'
                  and block.get('source_type') == 'text' and isinstance(block.get('url'), str)):
                yield block['url']


PUBLIC_LOCATOR_FIELDS = ('unit', 'arch_layer', 'code_location', 'human_reason', 'error_type', 'upstream_status')


def failure_locator(error, *, unit, resource='io', redactor):
    """Stable source coordinates and a public explanation, never exception arguments."""
    code = getattr(error, 'code', None)
    detail = redactor.public_text(str(error))
    lowered = detail.lower()
    status = getattr(error, 'status_code', None)
    if status is None:
        status = getattr(getattr(error, 'response', None), 'status_code', None)
    if code == 'RESOURCE_BUSY':
        reason = '调度队列已满'
    elif 'queue' in lowered and ('timeout' in lowered or 'timed out' in lowered):
        reason = '调度排队超时'
    elif unit == 'model' and ('insufficient_quota' in lowered or 'quota' in lowered and status == 429):
        reason = '模型额度耗尽'
    elif unit == 'model' and (isinstance(error, TimeoutError) or 'timeout' in lowered or 'timed out' in lowered):
        reason = '模型响应超时'
    elif unit == 'model' and (status == 429 or '429' in lowered):
        reason = '模型请求限流'
    elif code in ('NODE_TIMEOUT', 'TASK_TIMEOUT'):
        reason = '节点执行超时' if code == 'NODE_TIMEOUT' else '任务执行超时'
    elif code == 'TOKEN_BUDGET_EXCEEDED':
        reason = '模型 Token 预算已耗尽'
    elif code == 'TASK_CANCELLED':
        reason = '任务已取消'
    elif unit == 'tools':
        reason = '工具调用失败：' + detail[:512]
    else:
        reason = {'prompt': '提示词组装失败', 'middleware': '中间件执行失败',
                  'model': '模型调用失败'}.get(unit, 'Agent 执行失败')
    location = f'{type(error).__module__}:{type(error).__qualname__}'
    origin = error
    seen = {id(origin)}
    while (cause := origin.__cause__ or origin.__context__) is not None and id(cause) not in seen:
        origin = cause
        seen.add(id(origin))
    trace = origin.__traceback__
    while trace is not None:
        location = f"{trace.tb_frame.f_globals.get('__name__', 'unknown')}:{trace.tb_frame.f_code.co_qualname}"
        trace = trace.tb_next
    adapter = 'llm_adapter' if unit == 'model' else 'tool_adapter' if unit == 'tools' else unit
    layers = ['step_engine', resource + '_scheduler', adapter] if unit in ('model', 'tools') else ['agent_factory', adapter]
    result = {'unit': unit, 'arch_layer': layers, 'code_location': redactor.public_text(location),
              'human_reason': redactor.public_text(reason), 'error_type': redactor.public_text(type(error).__name__)}
    if type(status) is int:
        result['upstream_status'] = status
    return result


class NodeEvidence:
    """Observer invoked by the engine and scheduler; no provider callbacks or proxies."""

    def __init__(self, context: RunContext, journal: Journal, redactor: EvidenceRedactor, guard=None):
        self.context = context
        self.journal = journal
        self.redactor = redactor
        self.guard = guard
        self._loop = asyncio.get_running_loop()
        self._contexts = {}
        self._specs = {}
        self._started = set()
        self._completed = set()
        self._delivered = {}
        self._tool_events = set()
        self._failures = {}
        self._resources = {}
        self._work = {}
        self._units = {name: 'unused' for name in ('prompt', 'tools', 'middleware', 'model')}
        self._units.update(prompt='healthy', middleware='healthy')
        self._agent_failure = None

    async def _on_host(self, operation):
        if asyncio.get_running_loop() is self._loop:
            return await operation
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(operation, self._loop))

    async def before_work(self, spec):
        self._specs[spec['work_id']] = spec
        if self.guard is not None:
            self.guard.check()

    async def start_work(self, spec):
        if asyncio.get_running_loop() is not self._loop:
            return await self._on_host(self.start_work(spec))
        if self.guard is not None:
            self.guard.check()
        self._started.add(spec['work_id'])
        if spec['kind'] != 'model':
            return
        context = self._contexts.pop(spec['work_id'], None)
        if context is None:
            context = {**spec['request'], 'step_index': spec['step_index'], 'work_id': spec['work_id']}
        step = spec['step_index']
        context['delivery'] = 'pending'
        await self.journal.emit(self.context, Event('step.context', self.redactor.value(context, structured_text=True),
                                                   source='step_engine', layer='model',
                                                   round_id=step, work_id=spec['work_id']))

    async def delivery(self, spec, generated):
        if asyncio.get_running_loop() is not self._loop:
            return await self._on_host(self.delivery(spec, generated))
        if spec['kind'] != 'model' or spec['work_id'] in self._delivered:
            return
        self._delivered[spec['work_id']] = generated
        step = spec['step_index']
        entries = [Event('step.delivery', {'step_index': step, 'generated': bool(generated)},
                         source='step_engine', layer='model', round_id=step, work_id=spec['work_id'])]
        if not generated:
            await self.journal.emit(self.context, *entries)
            return
        for message in spec['request'].get('messages', []):
            data = message.get('data', message)
            if message.get('type', data.get('type')) != 'tool':
                continue
            for text in _message_texts(message):
                entries.append(Event('model.feedback', {'phase': 'input', 'text': self.redactor.text(text)},
                                     source='step_engine', layer='model', model=True, round_id=step,
                                     call_ref=self.redactor.call_ref(data.get('tool_call_id'))))
        await self.journal.emit(self.context, *entries)

    async def after_work(self, spec, result):
        if asyncio.get_running_loop() is not self._loop:
            return await self._on_host(self.after_work(spec, result))
        work_id = spec['work_id']
        if work_id in self._completed:
            return
        self._completed.add(work_id)
        unit = 'model' if spec['kind'] == 'model' else 'tools'
        self._units[unit] = 'healthy'
        if (spec['kind'] == 'model' and isinstance(result, AIMessage)
                and self._delivered.get(work_id, False)):
            step = spec['step_index']
            if self.guard is not None:
                await self.guard.record_usage(self.context, self.journal, result.usage_metadata, step)
            entries = []
            for text in _text_parts(result):
                if match := _PLAN.search(self.redactor.public_text(text)):
                    entries.append(Event('model.plan', {'phase': 'output', 'summary': match[1][:256]},
                                         source='step_engine', layer='model', program=False, model=True, round_id=step))
            for call in result.tool_calls:
                ref = self.redactor.call_ref(call.get('id'))
                entries.append(Event('model.tool_choice', {'phase': 'output', 'tool_name': self.redactor.text(call['name'])},
                                     source='step_engine', layer='model', program=False, model=True,
                                     round_id=step, call_ref=ref))
                if call['name'] == 'write_todos' and isinstance(todos := call['args'].get('todos'), list):
                    texts = [item['content'] for item in todos if isinstance(item, dict) and isinstance(item.get('content'), str)]
                    if texts:
                        entries.append(Event('model.plan', {'phase': 'output', 'summary': self.redactor.text('; '.join(texts))[:256]},
                                             source='step_engine', layer='model', program=False, model=True,
                                             round_id=step, call_ref=ref))
            if entries:
                await self.journal.emit(self.context, *entries)
        if spec['kind'] == 'tool':
            content = getattr(result, 'content', None)
            payload = {'step_index': spec['step_index'], 'work_id': work_id,
                       'call_ref': spec['request'].get('call_id'), 'tool_name': spec['request']['name']}
            if isinstance(content, str):
                payload.update(result_type='text', line_count=len(content.splitlines()))
            else:
                payload['result_type'] = 'command' if hasattr(result, 'update') else 'blocks'
            kind = 'tool.error' if getattr(result, 'status', None) == 'error' else 'tool.result'
            await self.emit(kind, payload)
        if self.guard is not None:
            self.guard.check()

    async def failure(self, spec, error):
        if isinstance(error, StoreUnavailable):
            return
        unit = 'model' if spec['kind'] == 'model' else 'tools'
        if getattr(error, 'code', None) in ('TOKEN_BUDGET_EXCEEDED', 'TASK_CANCELLED'):
            unit = 'middleware'
        self._units[unit] = 'failed'
        self._failures[id(error)] = failure_locator(
            error, unit=unit, resource=self._resources.get(spec['work_id'], 'io'), redactor=self.redactor)
        if getattr(error, 'code', None) in ('NODE_TIMEOUT', 'TASK_TIMEOUT'):
            waiting = (spec['work_id'] not in self._started
                       or spec['kind'] == 'model' and self._delivered.get(spec['work_id']) is False)
            reason = '调度排队超时' if waiting else ('模型响应超时' if unit == 'model' else '工具执行超时')
            self._failures[id(error)]['human_reason'] = reason

    async def cancelled(self, reason, cancelled):
        active = next((spec for key, spec in reversed(self._specs.items()) if key not in self._completed), None)
        reason = reason.with_traceback(cancelled.__traceback__)
        if active is not None:
            await self.failure(active, reason)
        await self.finish(reason)

    def failure_details(self, error):
        current = error
        seen = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if id(current) in self._failures:
                return self._failures[id(current)]
            current = current.__cause__ or current.__context__
        return self._agent_failure

    async def emit(self, kind, payload):
        if kind == 'step.context':
            self._contexts[payload['work_id']] = payload
            return
        if kind == 'agent.failure':
            self._agent_failure = self.redactor.value(payload, structured_text=True)
            self._units[payload.get('unit', 'middleware')] = 'failed'
            return
        step = payload.get('step_index')
        work_id = payload.get('work_id')
        key = (kind, work_id)
        if work_id is not None and kind in ('tool.result', 'tool.error') and key in self._tool_events:
            return
        call_ref = self.redactor.call_ref(payload.get('call_ref'))
        layer = 'tool' if kind.startswith('tool.') else 'model'
        data = self.redactor.value(payload, structured_text=kind in ('model.output', 'model.error', 'tool.error'))
        if call_ref is not None:
            data['call_ref'] = call_ref
        if kind == 'tool.error':
            self._units['tools'] = 'failed'
        elif kind == 'tool.result':
            self._units['tools'] = 'healthy'
        await self.journal.emit(self.context, Event(kind, data, source='step_engine', layer=layer,
                                                  round_id=step, work_id=work_id, call_ref=call_ref))
        if work_id is not None and kind in ('tool.result', 'tool.error'):
            self._tool_events.add(key)

    def measured(self, spec, values, resource):
        self._resources[spec['work_id']] = resource
        self._work[spec['work_id']] = values

    async def finish(self, error=None, *, unit=None):
        locator = None
        if error is not None:
            observed = self.failure_details(error) or {}
            locator = failure_locator(error, unit=unit or observed.get('unit', 'middleware'), redactor=self.redactor)
            locator.update({key: observed[key] for key in PUBLIC_LOCATOR_FIELDS if key in observed})
            self._units[locator['unit']] = 'failed'
        queue_ns = sum(item.get('queue_ns') or 0 for item in self._work.values())
        complete = all(item.get('execution_ns') is not None for item in self._work.values())
        known_execution_ns = sum(item.get('execution_ns') or 0 for item in self._work.values())
        payload = {'units': {key: {'status': value} for key, value in self._units.items()},
                   'queue_ns': queue_ns, 'execution_ns': known_execution_ns if complete else None,
                   'timing_complete': complete, 'failure_locator': locator}
        if locator is not None:
            payload.update(locator)
        await self.journal.emit(self.context, Event('node.diagnostic', payload, source='step_engine', layer='agent'))
        return locator
