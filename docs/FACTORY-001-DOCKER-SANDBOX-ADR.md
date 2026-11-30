# ADR — FACTORY-001 B1: prova Docker do Copilot CLI

- **Data:** 2026-11-27
- **Estado:** aprovado com ressalvas para prova técnica; não libera runtime de produção.
- **Baseline:** `factory/v2`, `c07218498cd1d95b494aa94a9fe691a60f984b59`.

## Decisão

Usar a imagem oficial `ghcr.io/github/copilot-cli` na versão `1.0.117`, fixada pelos digests imutáveis para `linux/amd64` e `linux/arm64`. Sobrescrever o entrypoint documentado da imagem para executar `copilot --version` e `copilot --help`. Não autenticar, não chamar modelo e não montar credenciais.

Esta fatia demonstra somente o CLI e a fronteira do container. Não integra interface, runtime de produção, login, permissões de agente, egress para serviço Copilot ou cobrança. A documentação oficial posiciona a imagem primariamente como servidor para Copilot SDK; a invocação direta da CLI por entrypoint é uma prova específica desta fatia, não uma declaração de suporte de produção.

## Controles da prova

- Container efêmero por comando, daemon Docker Linux local e imagem oficial fixada por digest.
- UID/GID `10001:10001`; `--cap-drop=ALL`; seccomp padrão do daemon; `no-new-privileges=true` validado como valor exato; rootfs somente leitura; rede `none`; limites de 1 CPU, 2 GiB de memória, swap zero e 64 PIDs. `/tmp` é tmpfs `noexec` de 16 MiB. `TMPDIR` e `XDG_CACHE_HOME` redirecionam extração/cache para `/var/tmp`, tmpfs de 1 GiB com `nosuid,nodev` e `exec` explicitamente habilitado para o addon nativo oficial. Nenhum caminho do host é montado nessa área.
- Única montagem: workspace efêmero dedicado, somente leitura e modo `0555`, permitindo que UID 10001 leia e percorra o diretório sem conceder escrita. Sem montagem de HOME, credenciais ou socket Docker. `COPILOT_HOME` aponta para temporário interno ao container.
- `--log-driver=none` impede persistência de logs do container no daemon. Capturas do cliente Docker e do attach limitam stdout e stderr a 64 KiB cada, continuam drenando o pipe e descartam excedentes para evitar crescimento de memória.
- Cliente Docker usa diretório de configuração temporário e remove variáveis de credenciais conhecidas. Nenhum valor real é lido ou registrado.
- Timeout/cancelamento param o container, removem-no e verificam que não restou container com aquele ID. Qualquer falha de daemon, configuração ou cleanup termina como bloqueio, sem execução no host.

Docker compartilha o kernel com o host; esta prova reduz acesso, não demonstra isolamento absoluto. O daemon local desta auditoria não estava ativo, e ferramentas/endpoint rootless não estavam disponíveis. O job de CI reproduz a prova em runner Linux Docker; esse runner usa daemon gerenciado pelo CI e não certifica o ambiente local/rootless do PO.

## Critérios de aceite verificáveis

- Pré-verificação exige daemon Linux acessível, seccomp ativo e a imagem local correspondente ao digest fixado; daemon ausente resulta em `BLOQUEADO`, exit code 2.
- `docker inspect` confirma o digest, UID/GID não-root, remoção de capabilities, seccomp padrão, valor exato de `no-new-privileges`, rootfs somente leitura, rede `none`, limites de CPU/memória/swap/PIDs, log driver `none`, bind exclusivo do workspace em `Mounts` e tmpfs limitados apenas a `/tmp` e `/var/tmp` via `HostConfig.Tmpfs`.
- `copilot --version` retorna `1.0.117` e `copilot --help` retorna uso dentro do container.
- Provas negativas confirmam canário externo inacessível, workspace legível/não gravável pelo UID 10001, credenciais fictícias não encaminhadas, ausência de socket Docker, processo sem privilégios de escrita e conexão externa bloqueada. O cgroup confirma swap zero.
- Antes de testar cancelamento, o executor observa `State.Running=true`; após a parada, exige `State.Running=false` e confirma remoção. Timeout também exige remoção.
- A prova reporta `model_calls_initiated=0` apenas para os comandos executados nesta prova (versão, ajuda, probes e `sleep`), não como telemetria do provedor. Credenciais reais não são fornecidas; valores fictícios são injetados para testar filtragem, e a inspeção valida que variáveis conhecidas não chegam ao container. Isso não é inventário de todas as credenciais do host. O job de CI deve ficar verde para existir evidência real; testes unitários locais, isoladamente, não aprovam a fatia.

## Reprodução

Requisitos: Docker Engine Linux disponível; não requer Docker Compose, login Copilot ou dependências Python externas.

```bash
python3 scripts/factory_001_docker_sandbox.py pull
CH_FACTORY001_DOCKER_INTEGRATION=1 \
  python3 -m unittest discover -s tests -p 'test_factory_001_docker_sandbox.py' -v
```

O comando `pull` baixa apenas a imagem pública identificada pelo digest da arquitetura. A prova real imprime uma linha `FACTORY001_DOCKER_EVIDENCE` com versão, digest, controles e resultado de cleanup; não imprime transcript ou credencial. Se Docker/controles/imagem estiverem indisponíveis, o processo retorna falha e `BLOQUEADO`.

O job `factory-001-docker-sandbox.yml` executa os mesmos testes unitários e de integração em PR para `factory/v2`, com `contents: read`, sem secrets declarados; o checkout não persiste credenciais, e nenhum token é mapeado para os passos do sandbox.

## Evidência e limites

Evidência real requer conclusão verde do job dedicado. Verificação local no baseline original: Docker CLI `29.10.1` e Compose `5.8.0` existem, mas `docker version` não alcança o daemon em `/var/run/docker.sock`; não foram encontrados `dockerd-rootless.sh`, `docker-rootless-setuptool.sh`, `rootlesskit` ou sockets rootless nos caminhos verificados. Portanto, aquela estação não podia produzir evidência local de container. O ensaio do CLI revelou que seu cache usa `${HOME}/.cache`, que inicialmente gravava em `/tmp/.cache` e excedia o tmpfs noexec. O pacote Linux x64 oficial publicado para `1.0.117` tem 165,249,950 bytes comprimidos. `XDG_CACHE_HOME` e `TMPDIR` agora direcionam o cache para `/var/tmp`, tmpfs separado, limitado a 1 GiB com `exec` explícito para mapear o addon nativo, mantendo `/tmp` noexec e o rootfs read-only; a memória do container é limitada a 2 GiB e o limite swap é igual ao limite de memória, desabilitando swap no container. Capturas de stdout/stderr são limitadas individualmente a 64 KiB, e o daemon não persiste logs do container. A imagem pública `1.0.117` foi inspecionada em 27/11/2026; o índice publicado foi `sha256:b0c9fef096b841c0ed1ad121b8d389b09eaf1f7995b40b0383668f523cc09146`, com manifests por arquitetura fixados abaixo:

- `linux/amd64`: `sha256:6a816154086e00511cdc87563def1bb529dffef966288b0ce26677af7eb3ff1c`
- `linux/arm64`: `sha256:dcb3397e37c80f0a7edccd72d8af1ac78bf6086c37d1fe2772f1e5cbaebdb8e4`

Permanecem fora da prova: rootless local, contenção de egress para chamadas reais, autenticação oficial em container, limites/consumo de créditos, telemetria do provedor, inventário de credenciais desconhecidas, resistência a escape de kernel e avaliação independente da imagem/runtime.

## Fontes oficiais consultadas

- [GitHub Copilot CLI](https://docs.github.com/en/copilot/concepts/copilot-surfaces/copilot-cli)
- [Imagem oficial `ghcr.io/github/copilot-cli`](https://github.com/github/copilot-cli/pkgs/container/copilot-cli)
- [Guia oficial da imagem container](https://github.com/github/copilot-cli/blob/main/container/README.md) documenta a substituição do entrypoint para executar `copilot --version`.
