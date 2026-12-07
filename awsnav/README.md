# awsnav (pilot)

A spec-driven rewrite experiment for aws-tui. Resource types and the
relations between them are declared in YAML (`src/awsnav/specs/`). Generic
machinery handles the API calls, pagination, caching, views, key bindings and
navigation. No Python code is specific to any AWS service.

```sh
uv sync --extra demo
uv run awsnav --demo                    # browse a seeded fake AWS (moto): EC2, ELB, ACM, S3, Lambda, Logs, IAM, KMS, Secrets Manager, ECS, DynamoDB, ElastiCache, CloudFront; no credentials
uv run awsnav --profile foo --region us-west-2
uv run awsnav --check                   # validate specs against the AWS API models
uv run pytest
```

## Keys

| Key | |
|---|---|
| `enter` | the type's `enter` relation if it applies (open a bucket/folder), else the detail view |
| `d` | detail view (raw item as a tree; underlined IDs/ARNs are links), on types where Enter is taken |
| `g` | "go to" menu: every relation, document and tags for the item |
| per-type letters | relations / documents, from the spec (shown in the footer, greyed out when they don't apply) |
| `t` | tags |
| `y` | raw JSON (in detail view) |
| `/` | filter rows |
| `:` | jump to any known ID, ARN (functions, versions, aliases, layers, log groups, ...) or `s3://bucket/key` URI |
| `r` / `esc` / `q` | refresh / back / quit |
| `j` / `k` | down / up in lists, the detail tree, menus and documents |
| `h` / `l` | pan the view left / right when it's wider than the screen |

## The model

A **resource type** is a virtual table:

```yaml
LoadBalancer:
  id: LoadBalancerArn                     # JMESPath over one item
  label: LoadBalancerName
  list: {op: DescribeLoadBalancers, items: LoadBalancers}
  lookup: {pattern: '^arn:...:loadbalancer/', params: {LoadBalancerArns: [$id]}}
  columns: {Name: LoadBalancerName, Type: title(Type), ...}
  relations: ...
  tags: true                              # service-level default (inline or via an API call)
```

A **relation** is a query on another type, with parameters filled in from the
selected item. One concept covers all three kinds of link:

```yaml
Listeners:      {to: Listener, key: L, params: {LoadBalancerArn: $.LoadBalancerArn}}         # child
Security Groups: {to: ec2.SecurityGroup, params: {GroupIds: $.SecurityGroups}}               # reference
Instances:      {to: Instance, params: {Filters: [{Name: instance.group-id, Values: [$.GroupId]}]}}  # reverse reference
Load Balancers: {to: elbv2.LoadBalancer, match: {SecurityGroups: $.GroupId}}                 # client-side join
Instance:       {to: ec2.Instance, params: {InstanceIds: [$.Target.Id]}, when: "starts_with(Target.Id, 'i-')"}
```

Template rules: `$.expr` is JMESPath over the source item, and `$id` is its identity.
If a reference resolves to null or `[]`, the relation is *unavailable*: it is greyed out
and never runs. This matters because an empty `GroupIds` would otherwise list everything.

**Documents** are text views produced by an API call (`User Data`: `DescribeInstanceAttribute`
→ base64 decode). **Lookup patterns** make any matching ID/ARN in any detail view a link,
and power `:` jump.

### Constructs added for S3

S3 needed no custom Python views. It needed six general additions to the spec, all checked by `--check`:

| Construct | Example | Why |
|---|---|---|
| `$ctx.X` | `GetObject: {Bucket: $ctx.Bucket, Key: $.Key}` | Items can read the parameters of the query that listed them. An S3 object doesn't know its bucket. The checker types `$ctx` against the *listing's input shape*. |
| `enter:` + `crumb: item` | `enter: Open` on folders | Enter drills into a folder. If the relation doesn't apply (an object), it falls back to detail. The breadcrumb reads `Objects › config/`, not `config/ › Open`. |
| `empty_on:` | `[NoSuchBucketPolicy]` | S3 reports "not configured" as an error. Those codes become empty results instead of failures. |
| `panels:` | bucket **Properties** (≈12 `GetBucket*` calls) | A key/value view built from many calls. Identical calls are deduplicated, calls run concurrently, and an error fails one row (shown red), not the whole screen. |
| `range:` / `filename:` | `GetObject` capped at 1 MiB | A ranged read with a "showing first N of M" notice. Syntax highlighting is picked by filename. Binary content is shown as a hex dump. |
| `Key?:` optional keys; lookup regex groups + `match` | `s3://(?P<bucket>…)/(?P<prefix>.*)` | A lookup can bind its parameters from named regex groups. Optional parameters are dropped when they don't resolve. |

Mixed tables type-check too. An object listing is `[CommonPrefixes, Contents][]`, so the checker
uses union types: a column must exist on *some* member. Reshaped rows like
`{Type: 'SQS', Target: QueueArn}` are checked as synthetic records.

### Lambda and CloudWatch Logs

These needed no new constructs, only two engine tweaks: tags can be a `{key: value}` map, and
`enter:` can open a document or panel as well as a relation (Enter on a log stream shows the
log). A few things fall out of the existing model:

- **Computed templates.** `$.` takes any JMESPath, so the function → log streams link is
  `logGroupName: "$.LoggingConfig.LogGroup || join('', ['/aws/lambda/', FunctionName])"`,
  and the log group → function link joins on that same computed expression.
- **Cross-service links both ways.** A function links to its VPC, subnets and security groups.
  Those link back to the functions attached to them. They are greyed out for functions outside a VPC.
- **`$ctx` again.** Versions and aliases don't carry their function name. Alias → version →
  aliases uses `$ctx.FunctionName`, and log stream → events uses `$ctx.logGroupName`.
- **Lookups for every ARN form.** Function, version (`:3`, `:$LATEST`), alias (`:live`),
  layer version and log group ARNs are all links. That includes the Lambda targets in S3 event notifications.

### IAM

IAM needed no new constructs and no engine changes. IAM is global, but boto3 already sends IAM
calls to the partition's global endpoint, so the regional invoker works as is.

- **YAML anchors instead of a "list via" construct.** A type has one list operation, but the same
  thing comes from several: attached policies from `ListAttached{Role,User,Group}Policies`, a group's
  members from `GetGroup`, a user's groups from `ListGroupsForUser`. Each source is its own small type
  that reuses the shared columns/relations through `&anchor` / `<<: *anchor`. So *user › Groups ›
  developers › Users* keeps the full Group and User views at every step.
- **Inline policies** list bare names. `items: "PolicyNames[].{PolicyName: @}"` reshapes them into
  records, and the document reads the principal from `$ctx` (`GetRolePolicy {RoleName: $ctx.RoleName}`).
- **Policy documents** come back URL-encoded on the wire, and botocore decodes them to objects.
  A managed policy's document is `GetPolicyVersion` at its `DefaultVersionId`. Older versions are a child table.
- **"Attached To"** (`ListEntitiesForPolicy`) is one mixed table of roles, users and groups.
  Each row type links with a `when:` guard, like the S3 Notifications table.
- **Cross-service links.** A Lambda function links to its execution role (`R`), and a role links to the
  functions that use it. An EC2 instance links to its instance profile (`I`), and the profile links to its
  roles and instances. Role, user, group, policy (AWS-managed too) and instance profile ARNs are all links.

### KMS and Secrets Manager

No new constructs and no engine changes. The checker learned to type `merge()`.

- **Two key types.** `ListKeys` returns only `KeyId` and `KeyArn`, so the Keys home list is bare and Enter
  opens a `DescribeKey` panel. Links from aliases, grants, secrets and functions go to `KeyDetail` instead:
  one key listed through `DescribeKey` (`items: "[merge(KeyMetadata, {KeyArn: KeyMetadata.Arn})]"`), with
  full columns. `DescribeKey` accepts a key ID, key ARN, alias name or alias ARN, so every reference form
  resolves. The two types share relations, documents and tags through anchors; the `merge` gives them the
  same `KeyArn` field.
- **Computed defaults.** A secret with no `KmsKeyId` uses the account's default key, so its link is
  `KeyId: "$.KmsKeyId || 'alias/aws/secretsmanager'"`.
- **Reshaped tags.** KMS tags are `TagKey`/`TagValue`: `items: "Tags[].{Key: TagKey, Value: TagValue}"`.
- **Secret values** are only fetched by the `Value` document (`v`), never on Enter or in a table. JSON
  values are pretty-printed, binary ones are hex dumps. A version's value reads its secret from `$ctx`.
- **Cross-service links.** Secret → KMS key and rotation function; Lambda function → KMS key; key → the
  secrets and functions it encrypts. Key, alias and secret ARNs are links.

### ECS

One new construct, `describe:`, and a checker fix. ECS list calls (`ListClusters`, `ListServices`, `ListTasks`,
`ListContainerInstances`) return bare ARNs. The full records come from the matching `Describe*` call, which takes
a capped number of ARNs per call (10 services, 100 of the rest):

```yaml
list:
  op: ListServices
  items: serviceArns
  describe:
    op: DescribeServices
    ids: services                 # the listed ARNs go here, `batch` at a time
    batch: 10
    params: {"cluster?": $ctx.cluster}   # $ctx is the list call's parameters
    items: services
```

The expansion lives in the invoker, so caching, relations, lookups and `match` see only full records. An empty
listing makes no describe call. The checker types rows from the describe step's output, checks that `ids` is a
list parameter of the describe call, and checks the describe parameters against the list call's input.

- **Task definitions follow the KMS pattern.** Revisions are bare ARNs reshaped into records
  (`split(basename(@), ':')` gives family and revision; `split` is a new JMESPath function). A
  `DescribeTaskDefinition` per revision would be one call per row. Enter on a revision opens
  `TaskDefinitionDetail`, which is also the target of links from services, deployments and tasks and of `:` jumps.
  `familyPrefix` is a prefix (`web` also lists `web-worker`), so revisions also `match` on family.
- **Computed join keys again.** A task's service is `match: {"join(':', ['service', serviceName])": $.group}`.
  A task's subnet is read from its ENI attachment (`attachments[].details[?name=='subnetId'].value[]`).
- **In-item child tables.** Deployments, service events and a task's containers are their own types listed through
  the same `Describe*` call with a deeper `items` path (`services[0].deployments`).
- **Cross-service links.** Service → target groups, subnets, security groups; task → subnet, container instance;
  container instance → EC2 instance; task definition → task and execution roles and its awslogs log groups;
  container definition → its log streams (by `awslogs-stream-prefix`). Cluster, service, task and task definition
  ARNs are links.
- **Checker fix.** JMESPath parses `a.b.c` as one subexpression with three children, and the checker only
  evaluated the first two. Paths of three or more fields were checked only as far as their second field.
  No existing spec had an error hiding there.

### DynamoDB

One new construct, `max_items:`, and one new JMESPath function, `unmarshal`.

- **The KMS pattern again.** `ListTables` returns bare names (`items: "TableNames[].{TableName: @}"`) and
  `DescribeTable` takes one table at a time, so the Tables home list is bare and Enter opens the Details panel
  (`DescribeTable`, `DescribeTimeToLive`, `DescribeContinuousBackups`). `TableDetail` lists one table through
  `DescribeTable` and is the target of links and `:` jumps; it adds tags (which need the ARN), the KMS key and stream
  triggers. Both share Items, Indexes, Backups and the panel through anchors. A bare table reaches it with `T`.
- **`max_items:`** stops paginating once a listing has that many items. `Scan` would otherwise read the whole table;
  Items are the first 500. The paginator is lazy, so no further pages are requested. It's part of the cache key.
- **`unmarshal(@)`** turns DynamoDB attribute values into plain JSON (`{"total": {"N": "19.5"}}` → `{"total": 19.5}`;
  sets become sorted lists, binary becomes base64). Items have no fixed attributes, so the table has one `Item`
  column of compact JSON and Enter shows it pretty-printed.
- **Indexes** are one mixed table of global and local indexes from `DescribeTable`
  (`[GSIs[].merge(@, {Scope: 'Global'}), LSIs[].merge(@, {Scope: 'Local'})][]`). Enter scans the index (`IndexName`
  is passed through), which shows only the items the index holds.
- **Cross-service links.** Table → KMS key and stream triggers (Lambda event source mappings); a mapping links back to
  its table (`split(EventSourceArn, '/')[1]`, guarded by `when:` so Kinesis ARNs don't match). Table, stream and backup
  ARNs are links, so the table ARNs in the demo's IAM policies open the table.

### ElastiCache

No new constructs and no engine changes.

- **Replication groups, shards and nodes.** A replication group (Valkey / Redis OSS) lists its shards (`NodeGroups`) and
  nodes (`NodeGroups[].NodeGroupMembers[]`) from the same `DescribeReplicationGroups` call, so a node row has its role
  and read endpoint. Enter on a group opens its nodes, and Enter on a node opens its cache cluster record. A shard's
  nodes are those members joined on `NodeGroupMembers[].CacheClusterId`.
- **Cache Clusters** lists every cluster: Memcached clusters, standalone nodes and replication group members.
  `DescribeCacheClusters` can't filter by replication group, so group → clusters is a client-side join. A replication
  group doesn't report its subnet group or security groups; they're on its member clusters.
- **Endpoints in the Details panel.** Cluster mode enabled has one configuration endpoint; disabled has a primary and
  a reader endpoint. Memcached has a configuration endpoint, and its nodes (`ShowCacheNodeInfo`) have their own.
- **`when:` on mixed tables again.** Events link to their source by `SourceType` (replication group, cluster,
  serverless cache, parameter group). Update actions link to a replication group or a cluster, whichever they name.
- **Per-type tags override.** Every type tags through `ListTagsForResource {ResourceName: $.ARN}` except reserved nodes,
  whose ARN is `ReservationARN`. The checker caught that one.
- **Cross-service links.** Replication group → KMS key and slow/engine log groups; cluster → security groups, subnet
  group, parameter group; subnet group → VPC and subnets; serverless cache → subnets, security groups, KMS key, user
  group. Back again: security group → clusters and serverless caches, VPC and subnet → subnet groups, KMS key →
  replication groups and serverless caches. Replication group, cluster, serverless cache, subnet group, parameter
  group, snapshot, user and user group ARNs are links.
- **The demo.** moto implements replication groups, clusters, subnet groups, snapshots and users. A shim makes clusters
  report their security groups, nodes and Memcached configuration endpoint, and records the replication group of Valkey
  nodes. moto doesn't create a group's member clusters, so the demo creates them. Parameter groups, user groups, events,
  service updates, reserved nodes and serverless caches aren't in moto; they're tested with botocore's `Stubber`
  (which checks each call and response against the API model) and show an error in `--demo`.

### CloudFront

No new constructs and no engine changes.

- **Origins, behaviors and invalidations.** Origins and cache behaviors are child tables listed from one `GetDistribution`
  call, like ECS deployments. They don't carry their distribution ID, so links back read `$ctx.Id`. The behaviors table
  ends with the default behavior (`merge(DefaultCacheBehavior, {PathPattern: 'Default (*)'})`), which CloudFront
  evaluates last. Enter on an invalidation shows its paths.
- **`{Quantity, Items}` lists.** CloudFront leaves out `Items` when a list is empty, so every list is `Items || []`. The
  checker caught a `!= null` that should have been ``!= `null` ``: a bare `null` is a field name in JMESPath.
- **Joins on origin domains.** An origin links to its bucket when its domain is an S3 endpoint
  (`split(DomainName, '.s3')[0]` covers both the REST and website endpoints) and to its load balancer by `DNSName`.
  Buckets and load balancers link back to the distributions in front of them the same way.
- **Joins across behaviors.** Functions and the three policy types link to distributions on the default behavior or any
  path behavior that uses them: `[DefaultCacheBehavior.CachePolicyId, CacheBehaviors.Items[].CachePolicyId][]`.
- **Functions** are listed once per stage (development and live). Enter shows the code.
- **Cross-service links.** Distribution → ACM certificate, origin buckets, origin load balancers, origin access controls
  and functions. Back again: certificate, bucket and load balancer → distributions. Distribution and function ARNs are links.
- **The demo.** moto implements distributions, invalidations, functions and origin access controls. A shim keeps a behavior's
  function associations and stops it reporting the default certificate when an ACM certificate is set. The policy types
  aren't in moto; they're tested with botocore's `Stubber` and show an error in `--demo`.

## Layout

| File | Role |
|---|---|
| `spec.py` | YAML → `ResourceType` / `Relation` / `Document`; loader-level validation (unknown targets, key clashes) |
| `expr.py` | JMESPath + custom functions (`title`, `tag`), parameter templates, cell formatting |
| `invoker.py` | the only boto3 caller: any op by name, paginators or a token fallback, cache |
| `engine.py` | graph operations: fetch, follow, lookup, tags, document |
| `checker.py` | static check of every spec against botocore shapes: ops, nested param names, required inputs, list/scalar mismatches, every JMESPath path |
| `app.py` | five generic Textual screens; per-type key bindings generated from the spec |
| `demo.py` | moto environment: VPC/subnets/SGs/instances/volume, ALB/TG/listener/rule, 3 buckets, 4 Lambda functions with layers/versions/aliases/triggers, log groups, IAM roles/users/groups/policies/instance profile, 2 KMS keys with aliases/grant, 3 secrets (JSON with rotation, versioned string with policy, binary), 2 ECS clusters with a Fargate service behind the ALB target group, an EC2-backed service on a container instance, a one-off task, 2 task definition families, 2 DynamoDB tables (one with a global and a local index, stream trigger, KMS key, TTL, PITR and a backup), ElastiCache: a Redis OSS replication group (KMS key, slow log, snapshot), a cluster-mode Valkey group with 2 shards, a Memcached cluster, a subnet group and a user; CloudFront: a distribution on the ALB and the assets bucket (OAC, viewer-request function, ACM certificate, logging, 2 invalidations) and a disabled one on the archive bucket's website endpoint |
| `specs/*.yaml` | `ec2`, `elbv2`, `s3`, `lambda`, `logs`, `iam`, `kms`, `secretsmanager`, `ecs`, `dynamodb`, `elasticache`, `cloudfront` |

## Known gaps

- Covers EC2 networking/compute, ELBv2, S3, Lambda, CloudWatch Logs, IAM, KMS, Secrets Manager, ECS, DynamoDB, ElastiCache and CloudFront so far.
- No links that need one call per parent. A function's layers can't be listed as a table, because `ListLayerVersions`
  takes one layer at a time; they're links in the detail view instead.
- Logs show the newest 1000 events per stream. There's no live tail and no search (`FilterLogEvents`) yet.
- Lambda function code (a presigned zip URL) isn't viewable. That would need an HTTP fetch and unzip step outside the AWS API.
- ECS: no reverse links into ECS (target group → services, role → task definitions), because services can only be
  listed one cluster at a time. A task ARN jump finds running tasks only (`ListTasks` can't fetch one task by ARN).
  Task → log stream isn't linked; container definitions link to streams by prefix. Task sets, capacity providers
  and scheduled tasks aren't covered. moto quirks in the demo: it ignores `ListTasks serviceName` (the service →
  tasks relation also matches on `group`, which is a no-op on AWS), crashes on `ListTasks containerInstance` when
  the cluster has Fargate tasks (so container instance → Tasks errors in the demo only), needs a small shim to run
  awsvpc tasks, and doesn't track cluster service counts or task status.
- No per-row enrichment calls yet. The Go app's listener "rule count" needs one call per row.
- No escape-hatch custom views. S3, KMS and Secrets Manager didn't need one. Secret values show on a key
  press with no confirmation step; a `confirm:` option on documents would add one.
- KMS: the Keys home list has no description column (that needs one `DescribeKey` per row). A key's Secrets
  link matches key IDs and ARNs, not secrets that name the key by alias. moto doesn't report rotation periods
  or reject rotation on asymmetric keys, so the demo shows `no` where AWS shows `not supported`.
- DynamoDB: items are a `Scan` of the first 500, with no `Query` by key and no notice that the list is capped (list
  screens have no note line yet). Attribute order is whatever the API returns; key attributes aren't pulled to the front,
  because the item listing doesn't know the table's key schema. The Tables home list has only names (one `DescribeTable`
  per row would be needed). There's no KMS key → tables link (tables can only be described one at a time). Global table
  replicas are a panel row, not links into other regions. Streams (the `dynamodbstreams` API) and exports aren't covered.
- ElastiCache: the Go app's single Clusters list (replication groups plus clusters outside them) would need a union of
  two calls, so they're two lists. A KMS key's replication groups match key IDs and ARNs, not aliases. Global
  datastores are a panel row, serverless snapshots and reserved node offerings aren't covered, and node-type-specific
  parameter values aren't shown. In the demo, parameter groups, user groups, events, service updates, reserved nodes
  and serverless caches error because moto doesn't implement them.
- CloudFront: certificates and Lambda@Edge functions live in us-east-1, so those links only work when the session region is
  us-east-1 (Lambda@Edge ARNs are links in the detail view, not a relation). Logging buckets, WAF web ACLs, origin groups,
  key groups, origin access identities, key value stores and continuous deployment policies show in the panel or detail view
  only. There's no lookup by `*.cloudfront.net` domain or bare distribution ID. In the demo, the policy types error because
  moto doesn't implement them.
- No write actions (delete, download to disk, presigned URLs).
- Cross-region ARNs need a per-region invoker. IAM works without one because boto3 routes it to the global endpoint.
- IAM: a principal's attached and inline policies are two tables. Merging them, as the Go app does, would need a
  union of two calls. Access key last-used is a panel, not a column, because it would need one call per row.
  An attached policy opens the policy row, and a second Enter opens its document. The demo can't show user
  permissions boundaries or instance profile tags, because moto doesn't implement them.
- The detail tree doesn't hide noise fields yet.
