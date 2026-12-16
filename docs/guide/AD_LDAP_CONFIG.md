# Active Directory / LDAP Configuration — Active Directory / LDAP 配置

[English](#english) | [中文](#中文)

______________________________________________________________________

## English

This guide covers three approaches to integrate Open ACE with Active Directory (AD) or other LDAP directories.

### Quick Reference

| Method | Use Case | Features |
|--------|----------|----------|
| ADFS SAML | Existing ADFS infrastructure | SSO with existing ADFS, certificate-based trust |
| Entra ID OIDC | Cloud-first environments | Modern OIDC flow, automatic token refresh |
| LDAP Direct | Pure on-prem AD, no federation | Direct bind, group-to-role mapping, directory sync |

### Option 1: ADFS SAML Configuration

Configure ADFS as a SAML 2.0 IdP. See [SSO_CONFIG.md](SSO_CONFIG.md) for detailed SAML configuration.

### Option 2: Microsoft Entra ID (Azure AD) OIDC

For cloud-first environments using Microsoft Entra ID:

```json
POST /api/sso/providers
{
  "name": "microsoft",
  "provider_type": "oidc",
  "client_id": "your-entra-client-id",
  "client_secret": "your-entra-client-secret",
  "redirect_uri": "https://your-openace-domain/api/sso/callback/microsoft",
  "predefined": true
}
```

### Option 3: LDAP Direct Configuration

For pure on-prem AD environments without federation services.

#### Register LDAP Provider

```json
POST /api/sso/providers
{
  "name": "corporate-ad",
  "provider_type": "ldap",
  "client_secret": "your-bind-password",
  "extra_params": {
    "server_url": "ldaps://ad.your-company.com",
    "base_dn": "dc=your-company,dc=com",
    "bind_dn": "cn=openace-service,ou=Service Accounts,dc=your-company,dc=com",
    "username_attr": "sAMAccountName",
    "use_ssl": true,
    "verify_cert": true,
    "default_tenant_id": 1,
    "group_mappings": [
      {
        "group_dn": "cn=Admins,ou=Groups,dc=your-company,dc=com",
        "target_type": "role",
        "target_value": "tenant_admin",
        "priority": 100
      }
    ]
  }
}
```

#### Key Parameters

| Parameter | Required | Description |
|-----------|----------|-------------|
| `server_url` | Yes | LDAP server URL (`ldap://` or `ldaps://`) |
| `base_dn` | Yes | Base DN for user searches |
| `bind_dn` | Recommended | Service account DN for searches. Must be paired with `bind_password` (stored in `client_secret`) |
| `bind_password` | If bind_dn set | Stored in `client_secret` (encrypted). Must be paired with `bind_dn` |
| `user_filter` | No | User search filter template. Supports placeholders `{object_class}`, `{username_attr}`, `{username}`. Default: `(&(objectClass={object_class})({username_attr}={username}))`. Directory sync replaces `{username}` with `*` |
| `group_filter` | No | Group search filter. Default: `(objectClass=group)` |
| `group_name_attr` | No | Attribute for group name. Default: `cn` |
| `group_member_attr` | No | Attribute for group membership. Default: `member` |
| `username_attr` | No | Attribute for username (default: `sAMAccountName`) |
| `use_ssl` | No | Use SSL/TLS (default: true for `ldaps://`) |
| `verify_cert` | No | Verify server certificate (default: true) |
| `start_tls` | No | Upgrade `ldap://` with StartTLS (default: false). Cannot be combined with `ldaps://`/`use_ssl` |
| `identity_attr` | No | Stable identity attribute (default: `dn`). A DN is an entry name, not a queryable attribute, so it is never sent in search attributes; AD deployments should set `objectGUID` so OU moves do not break identity |
| `timeout` | No | LDAP operation timeout in seconds. Default: `30` |
| `search_bind_mode` | No | Use the service account for user searches. Default is `true` when `bind_dn` + `bind_password` are both configured; otherwise `false` (direct bind mode). Set to `false` explicitly to disable service account search |
| `group_mapping_enabled` | No | Enable group-to-role/team mapping. Default is `true` when `bind_dn` + `bind_password` + `group_mappings` are all configured; otherwise `false` |
| `allow_email_linking` | No | Opt-in to linking a directory user to an existing local account by matching email (default: false). Leave off unless directory emails are trusted |
| `allow_plaintext_bind` | No | Explicitly permit `ldap://` without TLS (default: false). Not recommended — credentials cross the network in cleartext |
| `default_tenant_id` | Recommended | Target tenant for new users |
| `org_sync_max_runtime_seconds` | No | Maximum runtime for directory sync in seconds. Default: `1800` |
| `role_demotion_policy` | No | Role demotion policy: `"never"` (default, keep current role when no group matches) or `"on_login"` (demote to `role_demotion_default` on login). Issue #3544 |
| `role_demotion_default` | No | Default role for demotion when `role_demotion_policy` is `"on_login"`. Default: `"user"`. Set to `null` to keep current role. Issue #3544 |

#### Bind Mode Selection

Open ACE supports two LDAP authentication modes:

**Service Account Search Mode (Recommended)**

- **Use case**: Hierarchical OU structures, Active Directory environments, group mapping required
- **Configuration**: Set `bind_dn` + `bind_password` (stored in `client_secret`)
- **Behavior**: The system first binds as the service account to search for the user DN, then binds as the user to verify the password
- **Default**: Automatically enabled when `bind_dn` and `bind_password` are both configured

**Direct Bind Mode**

- **Use case**: Flat OU structures, simple OpenLDAP deployments
- **Configuration**: Only `base_dn` and `username_attr` required
- **Behavior**: User DN is constructed as `<username_attr>=<username>,<base_dn>` and used directly for binding
- **Limitations**: Cannot perform group mapping; user DN must be constructible from username
- **Note**: This mode often fails in hierarchical AD environments because user DNs cannot be predicted

**Important**: `bind_dn` and `bind_password` must be configured together or both left empty. Configuring only one is a configuration error.

Role mappings (`target_type: "role"`) only accept persistable roles: `platform_admin`, `tenant_admin`, `manager`, `user`, `readonly`. Mapping a group to an admin role is refused unless the user already holds an admin role. New users are subject to the tenant's `auto_provision_users` policy: if auto-provisioning is disabled, LDAP first login returns `403 auto_provision_disabled`.

#### Group-to-Role Mapping Behavior

**Issue #3544**: By default, LDAP group-to-role mapping is "upgrade-only" — when a user is removed from a mapped LDAP group, their local role is **not** automatically demoted. This conservative default prevents accidental privilege loss due to LDAP group misconfigurations.

| Scenario | Login Behavior | Directory Sync Behavior |
|----------|---------------|------------------------|
| User in mapped group | Role upgraded/maintained | Role unchanged |
| User NOT in mapped group (`role_demotion_policy=never`) | Role unchanged | Role unchanged |
| User NOT in mapped group (`role_demotion_policy=on_login`) | Role demoted to `role_demotion_default` | Role unchanged |

**Important**: Role mapping only applies during login. Directory sync (`org_sync_enabled`) does **not** modify user roles — it only creates teams and manages team memberships.

To enable role demotion on login:

```json
{
  "extra_params": {
    "role_demotion_policy": "on_login",
    "role_demotion_default": "user"
  }
}
```

To keep the current role when no group matches (no demotion):

```json
{
  "extra_params": {
    "role_demotion_policy": "on_login",
    "role_demotion_default": null
  }
}
```

**Admin role protection**: Demoting a user from an admin role (`platform_admin`, `tenant_admin`) to a non-admin role requires explicit configuration and is logged with `direction: "demotion"`.

#### Test Connection

```bash
curl -X POST /api/sso/providers/corporate-ad/test -H "Authorization: Bearer <admin-token>"
```

For LDAP providers, the top-level `success` is advisory only. Check `results[]` entries
`ldap_connection` and `base_dn` instead; OAuth-only checks (`authorization_url`, `client_id`,
`scope`) are skipped for LDAP and must not be treated as failures.

**Issue #3548**: Test connection behavior varies by mode:

| Mode | Configuration | Test Behavior |
|------|---------------|---------------|
| Service Account | `bind_dn` + `bind_password` + `search_bind_mode=true` | Tests service account bind + SUBTREE search permission |
| Direct Bind | No `bind_dn`/`bind_password` or `search_bind_mode=false` | Tests socket connectivity only (no permission validation) |

**Direct Bind Mode**: When `skipped: true` appears in `ldap_connection` result, the test only verified that the server is reachable. Permission tests are skipped because:

- No service account is configured, or
- `search_bind_mode` is explicitly set to `false`

The result `success: true` with `skipped: true` means the server is reachable but permission validity cannot be confirmed. Ensure your `username_attr` and `base_dn` allow user DN construction from the username.

**Identity attribute probe**: In service account mode the connection test includes the configured `identity_attr` in its probe search when the value is not `dn`. This can expose an invalid attribute name early, but it does not exercise the full user-login search.

**Service Account Mode**: The test verifies both:

1. Service account can bind
1. Service account has search permission on `base_dn`

If search fails (e.g., "Service account search failed"), the service account lacks read permissions. Contact your AD/LDAP administrator to grant appropriate permissions.

#### Web configuration checklist

1. In **Settings → SSO**, add a provider with type **LDAP / Active Directory** and a unique
   provider name. Reusing a name owned by another tenant is rejected with HTTP 409.
1. Fill `server_url` and `base_dn`; configure TLS (LDAPS or `ldap://` + `start_tls`). Cleartext
   binds require `allow_plaintext_bind: true`.
1. Enter the bind DN and bind password. The password is stored encrypted as `client_secret`
   and is never shown again. When editing an existing LDAP provider, you can leave the
   password field empty to keep the previously saved password—only enter a new password
   when explicitly rotating credentials (Issue #3551).
1. Use **Test** next to the provider in the provider list. A green result requires
   `ldap_connection` and `base_dn` to pass.
1. Sign out and use the **Domain account** form on the login page. **Select the
   target LDAP directory from the dropdown** (if multiple providers exist) or it
   will be auto-selected if only one provider is configured. The password is
   only sent to the selected provider (Issue #3540).
1. If directory sync is enabled, `default_tenant_id` and `org_sync_tenant_id` must stay inside
   your tenant unless you are a platform administrator. Tenant admins receive HTTP 403 when
   pointing them at another tenant.
1. LDAP providers cannot be reset to defaults via the API (HTTP 409); edit individual fields
   instead. Invalid legacy `group_mappings` values load as an empty array with a warning.

#### LDAP Login

```bash
POST /api/auth/ldap/login
{
  "username": "jsmith",
  "password": "user-password",
  "provider_name": "corporate-ad"
}
```

> **Note**: The `provider_name` parameter is required (Issue #3540). This ensures
> passwords are only sent to the user's selected LDAP directory.

### LDAP Directory Sync

Enable automatic synchronization of users and groups:

```json
{
  "extra_params": {
    "org_sync_enabled": true,
    "org_sync_tenant_id": 1,
    "org_sync_interval_minutes": 60,
    "user_base_dn": "ou=Users,dc=your-company,dc=com",
    "group_base_dn": "ou=Groups,dc=your-company,dc=com"
  }
}
```

Manual sync:

```bash
POST /api/admin/ldap/corporate-ad/sync
```

#### Sync Audit Logging

All LDAP organization sync operations are recorded in the audit log with action `ldap_org_sync`. Each audit entry includes:

- **Trigger**: `manual` (triggered via API) or `scheduled` (triggered by scheduler)
- **Provider name**: The LDAP provider that was synced
- **Tenant ID**: Target tenant for the sync
- **Status**: `success`, `partial`, or `failed`
- **Statistics**: Groups/users seen, teams created/updated, users created/linked/updated, memberships added/removed
- **Counts**: Warnings, errors, and conflicts encountered during sync
- **Severity**: `info` for success, `warning` for partial, `error` for failed

Query audit logs for LDAP sync operations:

```bash
GET /api/admin/audit-logs?action=ldap_org_sync
```

### Security Considerations

- Always use LDAPS (or `ldap://` with `start_tls: true`) in production to protect credentials. Cleartext `ldap://` binds require the explicit `allow_plaintext_bind: true` opt-in
- Verify certificates to prevent MITM attacks
- Use dedicated service account with minimal read permissions
- Restrict network access to LDAP ports
- Set `identity_attr` to `objectGUID` in AD so moving a user between OUs does not create a duplicate account or deactivate the old one
- Keep `allow_email_linking` disabled unless directory-controlled email attributes are trusted; an email match binds the directory identity onto an existing local account
- Directory sync fails closed: if a full paged snapshot cannot be read, no users are deactivated and the run is marked FAILED with a recorded error

### Multi-Tenant Security Considerations

**Password Isolation Principle**: In multi-tenant deployments, user passwords are only sent to the LDAP provider explicitly selected by the user. The system does not send passwords to LDAP servers configured by other tenants.

**Permission Recommendations**:
- Allowing only platform administrators (`platform_admin`) to create LDAP providers minimizes risk
- If tenant administrators are allowed to create LDAP providers, ensure you understand the password isolation mechanism described above

**Login Flow**: Users must explicitly select the target LDAP directory when logging in, ensuring passwords are only sent to the intended server.

**Breaking Change Notice**: Starting from the current version, the LDAP login API requires a `provider_name` parameter. Older clients must be updated to support this parameter.

```bash
# Updated LDAP login API (Issue #3540)
POST /api/auth/ldap/login
{
  "username": "jsmith",
  "password": "user-password",
  "provider_name": "corporate-ad"
}
```

______________________________________________________________________

## 中文

本指南介绍 Open ACE 与 Active Directory (AD) 或其他 LDAP 目录集成的三种方式。

### 快速参考

| 方式 | 适用场景 | 功能特性 |
|------|----------|----------|
| ADFS SAML | 已有 ADFS 基础设施 | 与现有 ADFS 实现 SSO，基于证书信任 |
| Entra ID OIDC | 云优先环境 | 现代 OIDC 流程，自动刷新令牌 |
| LDAP 直连 | 纯本地 AD，无联合服务 | 直接绑定、组到角色映射、目录同步 |

### 方式一：ADFS SAML 配置

将 ADFS 配置为 SAML 2.0 IdP。详细配置请参阅 [SSO_CONFIG.md](SSO_CONFIG.md)。

### 方式二：Microsoft Entra ID (Azure AD) OIDC

适用于使用 Microsoft Entra ID 的云优先环境：

```json
POST /api/sso/providers
{
  "name": "microsoft",
  "provider_type": "oidc",
  "client_id": "你的 Entra 客户端 ID",
  "client_secret": "你的 Entra 客户端密钥",
  "redirect_uri": "https://你的域名/api/sso/callback/microsoft",
  "predefined": true
}
```

### 方式三：LDAP 直连配置

适用于纯本地 AD 环境，无需联合服务。

#### 注册 LDAP Provider

```json
POST /api/sso/providers
{
  "name": "corporate-ad",
  "provider_type": "ldap",
  "client_secret": "绑定账户密码",
  "extra_params": {
    "server_url": "ldaps://ad.your-company.com",
    "base_dn": "dc=your-company,dc=com",
    "bind_dn": "cn=openace-service,ou=Service Accounts,dc=your-company,dc=com",
    "username_attr": "sAMAccountName",
    "use_ssl": true,
    "verify_cert": true,
    "default_tenant_id": 1,
    "group_mappings": [
      {
        "group_dn": "cn=Admins,ou=Groups,dc=your-company,dc=com",
        "target_type": "role",
        "target_value": "tenant_admin",
        "priority": 100
      }
    ]
  }
}
```

#### 主要参数

| 参数 | 必需 | 说明 |
|------|------|------|
| `server_url` | 是 | LDAP 服务器 URL (`ldap://` 或 `ldaps://`) |
| `base_dn` | 是 | 用户搜索的 Base DN |
| `bind_dn` | 推荐 | 用于搜索的服务账户 DN。必须与 `bind_password`（存储在 `client_secret`）成对配置 |
| `bind_password` | 如果设置了 bind_dn | 存储在 `client_secret`（加密）。必须与 `bind_dn` 成对配置 |
| `user_filter` | 否 | 用户搜索过滤模板。支持占位符 `{object_class}`、`{username_attr}`、`{username}`。默认：`(&(objectClass={object_class})({username_attr}={username}))`。目录同步时 `{username}` 会替换为 `*` |
| `group_filter` | 否 | 组搜索过滤条件。默认：`(objectClass=group)` |
| `group_name_attr` | 否 | 组名称属性。默认：`cn` |
| `group_member_attr` | 否 | 组成员属性。默认：`member` |
| `username_attr` | 否 | 用户名属性（默认：`sAMAccountName`） |
| `use_ssl` | 否 | 使用 SSL/TLS（`ldaps://` 默认为 true） |
| `verify_cert` | 否 | 验证服务器证书（默认为 true） |
| `start_tls` | 否 | 对 `ldap://` 连接启用 StartTLS 升级（默认 false），不能与 `ldaps://`/`use_ssl` 同时使用 |
| `identity_attr` | 否 | 稳定标识属性（默认：`dn`）。DN 是条目名称而非可查询属性，不会出现在搜索属性中；AD 环境建议设为 `objectGUID`，避免 OU 移动后身份断裂 |
| `timeout` | 否 | LDAP 操作超时秒数。默认：`30` |
| `search_bind_mode` | 否 | 是否用服务账户搜索用户。默认值：当 `bind_dn` + `bind_password` 都配置时为 `true`，否则为 `false`（直接绑定模式）。显式设为 `false` 可禁用服务账户搜索 |
| `group_mapping_enabled` | 否 | 启用组到角色/团队映射。默认值：当 `bind_dn` + `bind_password` + `group_mappings` 都配置时为 `true`，否则为 `false` |
| `allow_email_linking` | 否 | 是否允许按 email 将目录用户关联到已有本地账户（默认 false）。仅在目录 email 可信时开启 |
| `allow_plaintext_bind` | 否 | 显式允许无 TLS 的 `ldap://` 明文绑定（默认 false），凭据会以明文传输，不推荐 |
| `default_tenant_id` | 推荐 | 新用户的目标租户 |
| `org_sync_max_runtime_seconds` | 否 | 目录同步最大运行时间秒数。默认：`1800` |
| `role_demotion_policy` | 否 | 角色降级策略：`"never"`（默认，无组匹配时保持当前角色）或 `"on_login"`（登录时降级到 `role_demotion_default`）。Issue #3544 |
| `role_demotion_default` | 否 | 当 `role_demotion_policy` 为 `"on_login"` 时的降级目标角色。默认：`"user"`。设为 `null` 可保持当前角色。Issue #3544 |

#### 绑定模式选择

Open ACE 支持两种 LDAP 认证模式：

**服务账号搜索模式（推荐）**

- **适用场景**：分层 OU 结构、Active Directory 环境、需要组映射
- **配置要求**：设置 `bind_dn` + `bind_password`（存储在 `client_secret`）
- **行为**：系统先以服务账号绑定搜索用户 DN，再以用户身份绑定验证密码
- **默认值**：当 `bind_dn` 和 `bind_password` 都配置时自动启用

**直接绑定模式**

- **适用场景**：扁平 OU 结构、OpenLDAP 简单部署
- **配置要求**：仅需 `base_dn` 和 `username_attr`
- **行为**：用户 DN 通过 `<username_attr>=<username>,<base_dn>` 构造，直接用于绑定
- **限制**：无法进行组映射；用户 DN 必须可从用户名构造
- **注意**：在分层 AD 环境中此模式通常无法定位用户

**重要**：`bind_dn` 和 `bind_password` 必须成对配置或同时留空。仅配置其中一个是配置错误。

角色映射（`target_type: "role"`）只接受可持久化角色：`platform_admin`、`tenant_admin`、`manager`、`user`、`readonly`；将组映射到管理员角色时，仅当用户已具备管理员角色才会生效。新建用户受租户 `auto_provision_users` 策略约束：若租户关闭自动开通，LDAP 首次登录返回 `403 auto_provision_disabled`。

#### 组→角色映射行为

**Issue #3544**：默认情况下，LDAP 组→角色映射采用「只升不降」策略——当用户从映射的 LDAP 组中移除后，其本地角色**不会**自动降级。此保守默认设置可防止因 LDAP 组配置错误导致的意外权限丢失。

| 场景 | 登录时行为 | 目录同步时行为 |
|------|-----------|---------------|
| 用户在映射组内 | 角色升级/保持 | 角色不变 |
| 用户不在映射组内（`role_demotion_policy=never`） | 角色不变 | 角色不变 |
| 用户不在映射组内（`role_demotion_policy=on_login`） | 角色降级到 `role_demotion_default` | 角色不变 |

**重要**：角色映射仅在登录时生效。目录同步（`org_sync_enabled`）**不会**修改用户角色——它只创建团队并管理团队成员关系。

启用登录时角色降级：

```json
{
  "extra_params": {
    "role_demotion_policy": "on_login",
    "role_demotion_default": "user"
  }
}
```

无组匹配时保持当前角色（不降级）：

```json
{
  "extra_params": {
    "role_demotion_policy": "on_login",
    "role_demotion_default": null
  }
}
```

**管理员角色保护**：将用户从管理员角色（`platform_admin`、`tenant_admin`）降级为非管理员角色需要显式配置，并在审计日志中记录 `direction: "demotion"`。

#### 测试连接

```bash
curl -X POST /api/sso/providers/corporate-ad/test -H "Authorization: Bearer <管理员token>"
```

对 LDAP provider，顶层 `success` 仅作参考，请以 `results[]` 中的 `ldap_connection` 和
`base_dn` 为准；OAuth 专属检查（`authorization_url`、`client_id`、`scope`）对 LDAP 会跳过，
不应视为失败。

**Issue #3548**：测试连接行为因模式不同而异：

| 模式 | 配置 | 测试行为 |
|------|------|----------|
| 服务账号模式 | `bind_dn` + `bind_password` + `search_bind_mode=true` | 测试服务账号 bind + SUBTREE 搜索权限 |
| 直接绑定模式 | 无 `bind_dn`/`bind_password` 或 `search_bind_mode=false` | 仅测试 socket 连通性（不验证权限） |

**直接绑定模式**：当 `ldap_connection` 结果中出现 `skipped: true` 时，表示测试仅验证了服务器可达性。权限测试被跳过，原因如下：

- 未配置服务账号，或
- `search_bind_mode` 显式设置为 `false`

`success: true` 配合 `skipped: true` 表示服务器可达但无法确认权限有效性。请确保 `username_attr` 和 `base_dn` 允许从用户名构造用户 DN。

**身份属性探测**：服务账号模式下，当 `identity_attr` 不是 `dn` 时，测试连接会把它加入探测搜索的属性列表，可提前暴露非法属性名；但该探测不等同于完整的用户登录搜索。

**服务账号模式**：测试验证以下两项：

1. 服务账号能够 bind
1. 服务账号对 `base_dn` 有搜索权限

若搜索失败（如 "Service account search failed"），表示服务账号缺少读取权限。请联系 AD/LDAP 管理员授予适当权限。

#### Web 配置验收清单

1. 在 **设置 → SSO** 中新增类型为 **LDAP / Active Directory** 的 provider，并使用唯一名称；
   使用其他租户已占用的名称会被拒绝（HTTP 409）。
1. 填写 `server_url` 与 `base_dn`，并配置 TLS（LDAPS 或 `ldap://` + `start_tls`）；明文绑定
   必须显式设置 `allow_plaintext_bind: true`。
3. 填写 Bind DN 与 Bind 密码。密码会作为 `client_secret` 加密保存，不会再次明文展示。
   编辑已有 LDAP provider 时，密码字段可留空以保留原密码——仅在显式轮换凭据时输入新密码（Issue #3551）。
4. 在 provider 列表点击 **测试**；只有 `ldap_connection` 与 `base_dn` 通过才视为连接正常。
5. 退出登录后在登录页使用 **域账号登录** 表单；**从下拉菜单选择目标 LDAP 目录**
   （若存在多个 provider），若仅配置一个 provider 则会自动选择。密码仅发送到用户
   选择的 provider（Issue #3540）。
6. 如启用目录同步，`default_tenant_id` 与 `org_sync_tenant_id` 必须在本租户范围内；
   租户管理员指向其他租户会返回 HTTP 403，平台管理员仅可指向已存在的租户。
1. LDAP provider 不支持“重置为默认”（API 返回 HTTP 409），请逐项编辑；旧配置中非法的
   `group_mappings` 会按空数组加载并给出提示。

#### LDAP 登录

```bash
POST /api/auth/ldap/login
{
  "username": "zhangsan",
  "password": "用户密码",
  "provider_name": "corporate-ad"
}
```

> **注意**：`provider_name` 参数为必填项（Issue #3540）。这确保密码仅发送到用户选择的 LDAP 目录。

### LDAP 目录同步

启用用户和组的自动同步：

```json
{
  "extra_params": {
    "org_sync_enabled": true,
    "org_sync_tenant_id": 1,
    "org_sync_interval_minutes": 60,
    "user_base_dn": "ou=Users,dc=your-company,dc=com",
    "group_base_dn": "ou=Groups,dc=your-company,dc=com"
  }
}
```

手动同步：

```bash
POST /api/admin/ldap/corporate-ad/sync
```

#### 同步审计日志

所有 LDAP 组织同步操作都会记录到审计日志，操作类型为 `ldap_org_sync`。每条审计记录包含：

- **触发方式**：`manual`（通过 API 触发）或 `scheduled`（由调度器触发）
- **Provider 名称**：同步的 LDAP provider
- **租户 ID**：同步的目标租户
- **状态**：`success`（成功）、`partial`（部分成功）或 `failed`（失败）
- **统计数据**：看到的组/用户数、创建/更新的团队数、创建/链接/更新的用户数、添加/移除的成员关系数
- **计数**：同步过程中遇到的警告、错误和冲突数量
- **严重级别**：成功为 `info`，部分成功为 `warning`，失败为 `error`

查询 LDAP 同步审计日志：

```bash
GET /api/admin/audit-logs?action=ldap_org_sync
```

### 安全考虑

- 生产环境始终使用 LDAPS（或 `ldap://` 配合 `start_tls: true`）以保护凭据；明文 `ldap://` 绑定需要显式设置 `allow_plaintext_bind: true`
- 验证证书以防止中间人攻击
- 使用具有最小读取权限的专用服务账户
- 限制 LDAP 端口的网络访问
- AD 环境建议将 `identity_attr` 设为 `objectGUID`，避免用户在 OU 间移动后产生重复账户或误停用旧账户
- 除非目录 email 属性可信，否则保持 `allow_email_linking` 关闭；email 匹配会将目录身份绑定到已有本地账户
- 目录同步采用 fail-closed 策略：当无法读取完整分页快照时，不会停用任何用户，同步标记为 FAILED 并记录可审计的错误

### 多租户环境下的安全考量

**密码隔离原则**：在多租户部署中，用户密码仅被发送到其明确选择的 LDAP provider。系统不会将密码发送到其他租户配置的 LDAP 服务器。

**权限建议**：
- 仅允许平台管理员（platform_admin）创建 LDAP provider 可最大程度降低风险
- 如需允许租户管理员创建 LDAP provider，请确保理解上述密码隔离机制

**登录流程**：用户登录时必须明确选择目标 LDAP 目录，确保密码仅发送到预期的服务器。

**Breaking Change 说明**：当前版本起，LDAP 登录 API 要求必须传递 `provider_name` 参数。旧客户端需更新以支持此参数。

```bash
# 更新后的 LDAP 登录 API（Issue #3540）
POST /api/auth/ldap/login
{
  "username": "zhangsan",
  "password": "用户密码",
  "provider_name": "corporate-ad"
}
```
