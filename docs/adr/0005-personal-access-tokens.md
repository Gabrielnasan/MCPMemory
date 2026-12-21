# ADR 0005 — Autenticação por Tokens de Acesso Pessoal na v1.0

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

Cada pessoa precisa autenticar-se com identidade própria na API do **MCPMemory**, sem compartilhar credenciais de banco de dados e sem exigir provedor de identidade externo pago ou complexo para a primeira instalação da dupla (Docker Compose em VPS pequena).

## Alternativas consideradas

1. **OIDC / OAuth2 completo desde F01:** excelente para grandes organizações, mas exige provedor externo (Keycloak, Auth0, Google), fluxos de callback em navegador e aumenta muito o escopo antes da fatia vertical T01.
2. **JWT autoassinado de longa duração sem revogação:** dificulta revogação imediata de acesso (exigida pelo cenário T11).
3. **Tokens de acesso pessoal opacos armazenados como hash SHA-256 no PostgreSQL:** revogáveis instantaneamente por consulta transacional, simples de emitir por CLI administrativa do servidor e compatíveis com CLI, MCP e automação.

## Decisão

Adotar na v1.0 **tokens de acesso pessoal opacos** gerados com 32 bytes criptograficamente aleatórios (`secrets.token_urlsafe`), armazenados no servidor exclusivamente como hash SHA-256 (com prefixo curto apenas para identificação em auditoria), emitidos e revogados via CLI administrativa do servidor (F01). Integração OIDC fica fora do escopo inicial da v1.0 e poderá ser adicionada como mecanismo complementar sem alterar o modelo de usuários e `memberships`.

## Consequências

- **Positivas:** revogação imediata garantida em cada requisição e página (T11), zero dependência de provedores externos, implementação auditável e segura.
- **Negativas:** rotação e emissão inicial dependem da CLI administrativa do servidor; requer proteção cuidadosa do arquivo local de credenciais na máquina do usuário (com suporte opcional a keyring do SO planejado em F05).
