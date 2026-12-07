# ADR 0001 — Deadline e supervisão de processos no Windows

- **Status:** Decidido (Alternativa B aprovada e implementada em fonte local em 2026-12-07; aguardando revisão independente e demais critérios de liberação)
- **Data:** 2026-12-07
- **Escopo:** adaptação Windows de `hermes-external-agents`; não altera o Hermes core nem o CLI oficial `agy`.
- **Decisores:** mantenedor do projeto e responsável pelo ambiente.

## Contexto

O runner usa um Windows Job Object e um watchdog em thread Python. Em revisão independente com fixtures sintéticas, um callback nativo que mantém o GIL impediu a execução oportuna do watchdog: o processo filho realizou uma ação após o prazo interno. O prazo só começa depois de `resume()`, e falhas de terminação e callbacks bloqueados também afetam o encerramento. Portanto, o texto atual de **hard process deadline** não corresponde à garantia demonstrada.

O Job Object ajuda a encerrar processos associados, mas **não é sandbox**: processos iniciados por um serviço externo, como WMI, podem ficar fora dele. O runner opera com os privilégios do usuário. O modelo de ameaça não inclui defender o usuário de código malicioso com os mesmos privilégios como se houvesse isolamento de segurança.

Além do deadline, a revisão reproduziu um caso em que bytes de stdout contendo um segundo `result` foram descartados durante limpeza e a execução retornou `SUCCESS`. Há corridas de cancelamento e limpeza. Esses problemas precisam de correção e revisão em qualquer alternativa; escolher um watchdog não os resolve automaticamente.

## Objetivos e requisitos

1. Especificar com precisão o instante de início, o significado e as limitações do deadline; não chamar de rígido o que não for demonstrado.
2. Encerrar o job no prazo mesmo se um callback Python do processo principal mantiver o GIL, na medida das garantias efetivamente verificadas do Windows.
3. Falhar fechado caso o supervisor não inicie, perca comunicação ou não consiga estabelecer o controle necessário; não permitir que o agente comece sem supervisão efetiva.
4. Evitar `SUCCESS` com saída não validada, erros de leitura, excesso de saída, cancelamento ou prazo expirado.
5. Manter privacidade do cache e das credenciais, sem extrair tokens nem alterar o runtime oficial do `agy`.

Nenhuma solução em espaço de usuário garante execução em tempo real sob suspensão do sistema, falha do kernel, desligamento, exaustão de recursos ou impossibilidade de executar o supervisor. A precisão, a tolerância e o comportamento sob essas condições devem ser definidos e medidos, não presumidos.

## Alternativas

### A — Watchdog Python no processo atual, deadline de melhor esforço

Manter a implementação em thread; corrigir os demais defeitos de protocolo, cleanup e cancelamento; retirar a alegação de prazo rígido e documentar os cenários em que ele pode ser ultrapassado.

- **Vantagens:** menor complexidade operacional; não cria processo auxiliar nem protocolo de comunicação.
- **Desvantagens:** callback que prende o GIL ou impede o progresso do processo pode atrasar a terminação; não atende ao requisito 2. Não deve ser usado como fronteira de segurança.
- **Custo/risco:** menor custo de implementação, mas risco residual explícito de execução além do prazo.

### B — Supervisor externo com controle do Job Object

Investigar um processo supervisor independente do processo Python que chama os callbacks. Ele deve possuir controle verificável do Job Object, acompanhar um relógio monotônico e solicitar encerramento no prazo. O protocolo de inicialização deve provar que o supervisor está pronto **antes** de liberar o processo suspenso. Definir quem cria e possui o job, como os handles são duplicados e fechados, como são propagados cancelamento, falha e saída, e o que acontece se supervisor ou controlador morrerem. Não assumir que um handle herdado ou duplicado produz as propriedades desejadas sem testes.

- **Vantagens:** o watchdog não depende do GIL do controlador; permite testar separadamente falhas do controlador e callbacks bloqueados.
- **Desvantagens:** mais processos, handles e estados; falhas e corridas no handshake e na posse de handles podem criar órfãos ou impedir `KILL_ON_JOB_CLOSE`; depuração e distribuição ficam mais complexas.
- **Custo/risco:** implementação e revisão maiores; requer protótipo e teste de crash em cada janela crítica. Ainda não é garantia de tempo real nem sandbox.

### C — Mecanismo nativo de temporização/limite do Windows

Investigar um mecanismo nativo que acione o encerramento sem depender do GIL do controlador, com API e ABI documentadas e ciclo de vida controlado. A viabilidade de usar timer, callback nativo ou limite de job para **tempo decorrido**, e de terminar o job corretamente nesse contexto, não foi demonstrada. Não presumir que limite de CPU equivale a deadline de relógio, nem chamar diretamente uma função Win32 com assinatura incompatível.

- **Vantagens:** pode evitar um processo supervisor dedicado, se houver mecanismo adequado e comprovado.
- **Desvantagens:** integração Win32/ABI delicada; é fácil reintroduzir dependência do GIL via callback Python ou criar corrida de handles; investigação adicional pode concluir que não atende aos requisitos.
- **Custo/risco:** desconhecido até protótipo e revisão de API; não recomendado como solução por suposição.

## Recomendação proposta

**Investigar a alternativa B por meio de protótipo isolado**, antes de decidir pela implementação definitiva. Ela separa o relógio de supervisão do GIL do controlador, mas sua viabilidade e garantias permanecem não verificadas. Comparar com C somente após identificar uma API documentada adequada. Se o custo de B não for aceitável, escolher A explicitamente, remover toda alegação de deadline rígido e aceitar seu risco residual; isso não equivale a satisfazer o requisito 2.

Esta recomendação **não autoriza implementação**, instalação em perfis de uso real, alteração de dependências ou mudança no core. A decisão será registrada após aprovação e depois de examinar resultados do protótipo.

## Critérios de aceitação antes de liberar

- O instante de início do deadline e a tolerância observada estão documentados; o intervalo entre início do processo e início da supervisão é testado.
- Testes sintéticos no Windows cobrem callback que mantém o GIL, callback bloqueado, inicialização malsucedida, cancelamento, timeout, saída excessiva, morte do controlador e do supervisor, além de cleanup e vazamento de handles. Repetições e limites de tempo são registrados.
- Testes de protocolo cobrem stdout ainda não consumido, `result` duplicado, erro de leitura e resultado após prazo; nenhum desses casos retorna sucesso indevido.
- As corridas da base SQLite e a disponibilidade com journal `delete-pending` são avaliadas separadamente; não relaxar verificações de ACL para contornar falhas.
- Uma revisão independente aprova o desenho e os testes; limitações residuais são documentadas. A suíte completa é executada no Windows e os testes Windows passam a ser executáveis em CI, mediante autorização separada para alterar CI.
- Teste real do CLI, se autorizado, usa perfil isolado, modelo explícito, `effort: low`, modo `plan` e não implica aprovação de segurança nem prova de sandbox.

## Consequências imediatas

- O trabalho local permanece sem commit e sem instalação em perfis de uso real até autorização explícita.
- O prazo existente no caminho Windows passou a usar supervisor externo (`supervisor.py`) e criação atômica em Job Object; limitação residual de escalonamento SO e caminhos POSIX permanecem documentados.
- O risco de identidade/corridas SQLite (`jobs.sqlite3` + sidecars `delete-pending`) foi endereçado no caminho Windows sem relaxar ACLs.

## Decisão

**Aprovada a Alternativa B** pelo responsável em 2026-12-07 após validação de protótipo isolado em Windows, seguida da correção SQLite (`ok` em 2026-12-07) e correções da revisão `assayer` (Gemini 4 Neon) executadas via `smith` (Gemini 4 Hydrogen).

### Implementado em fonte local (`E:\Projetos\hermes-external-agents-windows`)
- **`hea_runtime/supervisor.py`**: processo supervisor externo (`python -S -E`), fora do Job Object do alvo, valida flags (`KILL_ON_JOB_CLOSE`, sem breakaway) e finitude de `timeout_seconds` (`math.isfinite`, `> 0`), arma `armed_at = time.monotonic()` antes de emitir `ready`, e monitora `[cancel_event, stop_event, controller]` via `WaitForMultipleObjects`, encerrando o job por `TerminateJobObject`.
- **`hea_runtime/runner.py`**: criação atômica do líder suspenso dentro do Job Object via `CreateProcessW` (`CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT`, `PROC_THREAD_ATTRIBUTE_JOB_LIST`, `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`, buffer mutável `create_unicode_buffer`, unwind completo em falha pré-handoff); liberação de `_lock` durante handshake (`armed_at` limita o deadline do controlador via `min(armed_at, time.monotonic()) + timeout_seconds`); snapshot/limpeza de handles sob `_lock` antes de `_close_windows_supervisor`; liberação única de leitores; drenagem `PeekNamedPipe` em stdout enviada por `_stream_lines` com validação de `conversation_id` em `_result`.
- **`hea_runtime/client.py`**: criação/pinning atômico de `jobs.sqlite3` via `CreateFileW` (`OPEN_ALWAYS`, `_FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS`, `_FILE_SHARE_READ_WRITE`, sem `FILE_SHARE_DELETE`) verificando reparse point, diretório e `nNumberOfLinks == 1` antes de `_secure_windows_path`; verificação read-only de `sqlite_master` em `_ensure_schema`; retry limitado com deadline compartilhado (`_SQLITE_DELETE_PENDING_BUDGET = 2.0` s) contra caminho resolvido e erros transitórios de `sqlite3.connect` / `_run_db`.
- **`backend.py`, `scripts/build_plugins.py` e `plugins/`**: resolução de executável em `backend.py` alinhada a `_resolve_windows_executable` (`~`, `.exe`, sem lookup em CWD); rebuild limpo de `plugins/` com `shutil.copyfile` e `utf-8`/`\n`, sem `__pycache__`.
- **`tests/test_windows_runner.py`, `tests/test_client.py`, `tests/test_backend.py`, `tests/test_packaging.py`, `tests/test_runner.py`**: cobertura para callback nativo `ctypes.PYFUNCTYPE` prendendo o GIL (`timeout=1.2` s, `Sleep(2500)` ms), falha pré/pós-resume, morte de supervisor/controlador, Job aninhado, drenagem `PeekNamedPipe` + overflow/mismatches, contagem de handles (`3` repetições x 4 fluxos = 12 execuções, delta `<= 2`), pinning/hardlink sem mutação de DACL, `delete-pending` transitório vs persistente dentro do orçamento de `2.0` s, paridade byte-a-byte de `plugins/`.

### Evidências verificadas e pendências
- Rebuild (`scripts/build_plugins.py`) e suíte completa no Windows (`HEA_STRESS_SECONDS=5`, `PYTHONPATH` do runtime Hermes): `[stress] 10 iterations, 10 jobs, 10 rollbacks, 205 writer commits`, `Ran 158 tests in 144.287s`, `OK (skipped=23)` (23 skips = `RunnerTests` POSIX, cobertos por `WindowsRunnerTests`).
- `hermes plugins validate --json` em `plugins/external-agents` e `plugins/external-agents-agy`: ambos `ok: true`, `warnings: []`.
- **Pendências antes de liberar uso rotineiro:** eventual auditoria `sentinel` se solicitada, teste real isolado do CLI `agy` (se autorizado), adaptação/execução em CI e commit/instalação em perfil.
