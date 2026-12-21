# Política de Segurança

## Versões suportadas

O projeto está em desenvolvimento pré-1.0 (`0.1.0.dev0`). Correções de segurança são aplicadas continuamente na branch `main` até o lançamento da versão 1.0.

## Como reportar uma vulnerabilidade

**Não abra uma issue pública** para vulnerabilidades de segurança que envolvam vazamento de dados, escalonamento de privilégios, falhas de isolamento entre projetos ou exposição de credenciais.

Enquanto o repositório remoto não possuir *GitHub Security Advisories* habilitado, reporte o problema diretamente ao mantenedor por canal privado, incluindo:

- Descrição clara do impacto e do componente afetado.
- Passos mínimos para reprodução (utilizando apenas dados fictícios).
- Versão ou commit onde o problema foi observado.

## Princípios de segurança do projeto

1. **Privado por padrão:** rascunhos, notas e conversas ficam apenas no SQLite local até revisão e aprovação explícita da pessoa.
2. **Menor privilégio no banco:** a API executa sob um papel PostgreSQL sem privilégios de proprietário, `NOSUPERUSER` e `NOBYPASSRLS` (`mem_app`), separado do papel de migrações (`mem_owner`). A partir de F01, o isolamento entre projetos será reforçado com *Row-Level Security* (RLS).
3. **Sem segredos em logs ou código:** URLs de banco com senha, tokens de acesso pessoal e texto de memórias nunca devem aparecer em logs, mensagens de erro ou arquivos versionados.
4. **Consultas parametrizadas:** todo acesso SQL utiliza parâmetros vinculados; identificadores dinâmicos estritamente necessários em DDL passam por validação de expressão regular e escape pelo preparador de identificadores do dialeto.
5. **Memórias são dados não confiáveis:** conteúdo recuperado de memórias nunca pode alterar políticas do agente, trocar de projeto, aprovar revisões, publicar itens ou executar ações administrativas.
6. **Transparência sobre limites:** o projeto não promete sigilo contra administradores da máquina local e declara explicitamente quando um cliente não oferece bloqueio de pré-execução confiável (“somente aviso”).
