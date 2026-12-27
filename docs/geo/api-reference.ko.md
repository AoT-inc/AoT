# GIS API 레퍼런스

이 페이지의 모든 엔드포인트는 로그인(세션 쿠키 또는 [API 키](../Security.ko.md#api-keys))이 필요합니다. 데이터를 바꾸는 엔드포인트는 리소스에 따라 `edit_settings`, `edit_controllers`, `edit_plots` 중 하나의 권한이 추가로 필요하고, 특정 지도·시설에 묶인 엔드포인트는 호출자의 접근 그룹이 그 지도·시설을 포함하는지도 함께 검사합니다(`scope.can_operate`). 필요 권한이 `edit_settings`가 아닌 경우 각 절에 따로 표시했습니다.

> **알려진 중복:** `POST /api/geo/designs`, `GET`/`DELETE /api/geo/designs/<uuid>`, `GET`/`POST /api/geo/overlays` 는 코드에 각각 두 번(flask-restx 리소스 한 벌, 일반 Flask 라우트 한 벌) 정의돼 있습니다. Flask의 라우트 등록 순서 때문에 이 다섯 경로는 flask-restx 쪽만 실제로 동작하고, 일반 라우트 쪽 사본은 호출되지 않습니다. 아래 문서는 실제로 동작하는 flask-restx 쪽 동작을 기준으로 적었습니다. 이 중복은 내부 정리 대상이지 문서화된 계약의 일부가 아니며, 예고 없이 정리될 수 있습니다.

---

## 지도 디자인 { #design-maps }

"디자인"은 `GeoMap` 행 하나 — 자체 중심좌표/줌/레이어 상태를 갖고, 그 위에 그려진 모든 도형(부지, 구역, 시설, 장치)을 담는 이름 붙은 지도입니다. 지도를 만들고 고치고 지우고 되돌리는 작업은 `edit_settings`가 필요하며, 그 지도가 호출자에게 부여된 범위 안에 있어야 합니다(아니면 `403`).

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/init_design` | 가장 최근에 갱신된 지도를 불러옵니다 — 사용자별이 아니라 모두가 같은 지도로 들어옵니다. 지도가 하나도 없으면 설정된 기본 위치·줌으로 `Design Map 1`을 만들고, 기본값이 설정돼 있지 않으면 세계 전도(`[0, 0]`, 줌 2)로 만듭니다. 전체 상태를 반환합니다. |
| GET | `/api/geo/designs` | 모든 지도를 `{unique_id, name, latitude, longitude, zoom}` 형태로 나열합니다. 중심좌표와 줌은 각 지도에 저장된 카메라에서 가져오며, 저장된 카메라가 아예 없는 지도만 세계 전도 `[0, 0]` / 줌 2로 떨어집니다. |
| GET | `/api/geo/designs/list` | 지도 선택기가 쓰는, 위와 거의 동일한 두 번째 목록입니다. 응답 형태도 값도 위와 같습니다. |
| GET | `/api/geo/designs/<map_uuid>` | 지도 하나의 전체 상태: `{ok, uuid, name, state}`. 없으면 404. |
| POST | `/api/geo/designs` | 지도를 생성(`map_uuid` 생략)하거나 이름·상태를 수정합니다. 본문: `{map_uuid?, name, state}` — `state`는 기존 상태에 **병합**되며 통째로 교체되지 않습니다. 이미 없어진 `map_uuid`를 보내면 오류가 아니라 그 id로 새로 만듭니다. 생성 시에는 본문의 `center`/`zoom`을 쓰지 않고, 설정된 기본 시작 위치(설정이 없으면 세계 전도)에서 새 지도를 엽니다. 응답: `{ok, uuid, name}`. |
| DELETE | `/api/geo/designs/<map_uuid>` | 지도와 그 위의 모든 것(시설 설정값 → 시설 → 도형 → 지도 행 순)을 삭제합니다. 이 지도 밖에서 아직 참조하는 대상이 있으면 `409 {blocked: true}`를 반환합니다. |
| POST | `/api/geo/maps/<map_uuid>/restore-original` | 마이그레이션 이전 스냅샷(`original_data`)을 갖고 있는 지도 위 도형을 전부 그 스냅샷 상태로 되돌립니다. 응답: `{ok, map_uuid, restored, skipped}`. 마이그레이션 추적 컬럼이 아직 없으면(`alembic upgrade head` 필요) 400. |

---

## 오버레이 & 도형 (GeoJSON) { #overlays-shapes-geojson }

"오버레이"는 지도 위에 그려진 GeoJSON 피처 — 부지, 구역, 시설 외곽선, 장치 마커, 설비를 말합니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/overlays/list?map_uuid=&target_type=&parent_id=&device_id=` | 아래와 같은, 지도 하나의 `FeatureCollection` 입니다 — 다만 여기서는 걸러내는 인자 이름이 `type` 이 아니라 `target_type` 입니다. `map_uuid` 가 없으면 빈 컬렉션이 옵니다. |
| GET | `/api/geo/overlays?map_uuid=<uuid>&type=&parent_id=&device_id=` | 한 지도의 피처를 GeoJSON `FeatureCollection`으로 반환합니다. `type`은 예전 명칭도 함께 매칭합니다(`equipment` ⇒ `equipment_collection`, `aot_device` ⇒ `device`). 각 피처에는 서버가 `db_id`, `shape_uuid`(도형 자신의 식별자 — 클라이언트가 만든 `node_id`와는 다른 값), 해석된 `device_id`/`device_type`, `parent_id`, (`type=facility`인 경우) 3D 메타데이터를 채워 넣습니다. 묶여 저장된 설비는 나갈 때 다시 개별 피처로 풀립니다. `type`을 지정하지 않거나 `site`·`zone`으로 조회하면 응답에 `collapsed_zones`도 함께 담깁니다 — 반환된 구역 중 자기 부지와 겹쳐(윤곽이 거의 같고, 이름도 자기 것이 없고, 담긴 데이터도 없어) 별도 레이어로 그리는 대신 부지에 접어 넣어야 할 구역의 uuid 목록입니다. 응답에는 `ETag`가 붙으며, 이를 `If-None-Match`로 되돌려 보내면 지도가 바뀌지 않은 경우 본문 없는 `304 Not Modified`로 답하므로 큰 지도를 거듭 읽어도 재검증 비용만 듭니다. |
| POST | `/api/geo/overlays` | 한 `map_uuid` + `type`에 대한 일괄 저장/교체입니다. 이 페이지에서 가장 까다로운 엔드포인트라 아래 **상세**에 따로 설명했습니다. |
| POST | `/api/geo/overlays/delta` | 전체 피처 대신 바뀐 것만 보냅니다 — 큰 지도에 유리합니다. 본문: `{map_uuid, upserts: [...], deletes: [node_id_또는_db_id, ...]}`. 설비 upsert 는 묶음 행에 합쳐지고, 임시 스프링클러 점 마커는 이 경로에서도 걸러집니다. 이 경로도 `edit_settings`와 지도 스코프를 요구합니다. |
| GET | `/api/geo/sites` | `site` 타입 도형 전체를 GeoJSON으로. `?map_uuid=` 선택적. |
| GET | `/api/geo/zones` | `zone` 타입 도형 전체를 GeoJSON으로. `?map_uuid=` 선택적. |
| GET | `/api/geo/shapes/<category>` | 임의의 도형 카테고리(`site`, `zone`, `facility`, `feature` 등)를 GeoJSON으로. |
| POST | `/api/geo/generate-pipes` | 저장하지 않고 장치 사이 배관 경로만 계산합니다. 본문: `{parent_feature, ref_line, config, map_uuid}`. |

### 상세: `POST /api/geo/overlays` { #details-post-apigeooverlays }

- 들어온 피처를 `db_id` → `node_id` 순으로 기존 행과 매칭합니다. 나머지는 전부 여기서 파생됩니다.
- **본문에 없다고 삭제되지 않습니다.** 명시적인 `deletes: [node_id_또는_db_id, ...]` 목록, 또는 `features: []` + `allow_empty: true` 조합만 행을 지웁니다. (예전에 "본문에 없음"을 "삭제"로 처리하다가 도형이 통째로 날아간 사고가 있었습니다.)
- `aot_device`의 빈 본문은 모든 마커를 지우는 대신 그대로 거절됩니다 — 장치 배치는 오직 `POST /api/geo/device/location`을 통해서만 이뤄집니다.
- `equipment` 피처는 하나로 묶인 `equipment_collection` 행 하나로 저장됩니다(세트 전체를 통째로 교체). 그 외에는 피처 단위로 저장됩니다. 묶음 경로는 기존 세트를 먼저 지우므로, 빈 설비 본문은 `allow_empty: true`로 확인하지 않는 한 거절되고 몇 행을 지우려 했는지 함께 알려줍니다.
- 같은 설비 묶음 안에서, 스프링클러 커버리지 도형에는 한 겹의 안전장치가 더 있습니다 — 들어온 본문에 커버리지가 하나도 없는데 기존 묶음에는 있으면, `deletes`에 명시적으로 이름이 오르지 않은 커버리지 도형은 지워지는 대신 그대로 넘어갑니다.
- 임시로 뜨는 스프링클러 점 마커는 저장하지 않고 걸러냅니다 — 그런 마커만 담긴 본문은 빈 본문으로 취급됩니다.
- 기하 규칙은 무엇이든 쓰기 전에 검사하며, 잘못된 피처가 하나라도 있으면 저장 전체가 기하 오류로 중단됩니다(설비는 이 검사에서 제외).
- 시설에 **평면 그리기**로 만든 3D 구조 모형이 저장돼 있으면, 그 시설의 `facility` 피처는 기존에 저장된 기하를 그대로 유지합니다 — 이름 등 다른 속성은 이 저장에서 바뀔 수 있지만 여기서 옮기거나 모양을 바꿀 수는 없습니다. 그 도형은 평면과 `geometry_3d`에서 유도되므로, 이 엔드포인트로 옮기면 3D 모형과 장치 배치는 옛 자리를 그대로 가리키게 되고 다음 시설 저장이 도형을 되돌립니다. 이런 시설을 옮기려면 시설 편집 화면을 씁니다.
- `aot_type`, `device_id`, `channel_id`는 저장되는 JSON에서 제거됩니다 — 조회 시 파생되는 값이라 그대로 왕복 저장되리라 기대하면 안 됩니다.
- 응답: `{ok, count, id_map: {node_id: db_id}, stats: {deleted, updated, inserted}}` (설비 일괄 저장 경로는 `stats.mode: 'bulk_bundle'` 형태이며, 위 스프링클러 커버리지 안전장치가 작동했을 때는 `kept_coverage`도 함께 돌려줍니다).

---

## 검색 { #search }

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/search` | 검색 제공자로 설정된 GIS 입력 모듈을 통한 지오코딩/주소 검색. 본문: `{query, type: 'address' (기본값), layer_id?}`. `layer_id`로 특정 `GeoLayer`를 고를 수 있고, 없으면 지도의 `search_provider` 설정을 쓰다가 최종적으로 `gis_osm`으로 폴백합니다. 응답: `{ok, results}` (형태는 제공자마다 다름). |
| GET | `/api/geo/address?lat=&lng=` | 같은 GIS 입력 조회 문을 거친 역지오코딩(좌표 → 주소). 응답: `{ok: true, address, name, type, provider}` (`name` 은 공급자가 장소 이름을 주지 않으면 빈 문자열), 답할 공급자가 없으면 `{ok: false, code, message}`. 외부 지오코더의 첫 호출이 몇 초 걸릴 수 있어 성공한 답은 같은 자리(약 1m)마다 한 시간 담아 둡니다. 위치 시트가 고른 자리의 주소를 보일 때 부릅니다. |
| GET | `/api/geo/place-name?lat=&lng=` | 그 자리에 사용자가 붙인 이름 — 그 자리의 즐겨찾기 이름, 없으면 그 자리를 둘러싼 가장 작은 대지·구역의 이름, 둘 다 없으면 빈 문자열. 응답: `{ok, name}`. `lat`·`lng` 가 숫자가 아니면 `400`. |
| GET | `/api/geo/favorites` | 위치 시트의 즐겨찾기 중 호출한 사람에게 보이는 것 — 공유된 것과 본인이 담은 것. 응답: `{ok, favorites}`. |
| POST | `/api/geo/favorites` | `edit_settings` 필요. 본문: `{name, lat, lng, address, shared}` (`shared` 기본값 true). 같은 자리(약 1m)는 두 번 담기지 않습니다. 응답: `{ok, created, favorite}`. |
| PATCH | `/api/geo/favorites/<id>` | `edit_settings` 필요. 본문: `{name?, shared?}`. `shared` 는 담은 사람만 바꿀 수 있습니다. |
| DELETE | `/api/geo/favorites/<id>` | `edit_settings` 필요. 즐겨찾기를 뺍니다. |
| POST | `/api/geo/favorites/<id>/move` | `edit_settings` 필요. 본문: `{direction}` (`up` or `down`). 목록에서 한 칸 옮기고 새 `favorites` 를 돌려줍니다. |
| GET | `/api/geo/route` | [지도 설정](settings.ko.md#directions)에서 고른 길 찾기 서비스와 그 서비스의 키 저장 여부·이동 방식·최대 지점 수·교통 반영 여부. 고른 서비스를 쓸 수 없으면 `provider: null`. 키 자체는 싣지 않습니다. |
| POST | `/api/geo/route` | 주어진 지점을 차례로 지나는 경로. 본문: `{points: [{lat, lng}, ...], mode: car\|walk, depart_at: ISO 8601 또는 null}`. 응답: `{ok: true, route}`. 키가 없거나, 출발 시각이 지났거나, 그날의 호출 한도에 이르면 `{ok: false, code, message}`. |
| GET | `/api/geo/routes` | 경로 즐겨찾기 중 호출한 사람에게 보이는 것 — 공유된 것과 본인이 담은 것. 응답: `{ok, routes}`. |
| POST | `/api/geo/routes` | `edit_settings` 필요. 본문: `{name, points: [{name, lat, lng}, ...], mode: car\|walk, shared}`. 경로선은 저장하지 않고 지점과 이동 방식만 저장합니다. 응답: `{ok, route}`. |
| PATCH | `/api/geo/routes/<id>` | `edit_settings` 필요. 본문: `{name?, points?, mode?, shared?}`. `shared` 는 담은 사람만 바꿀 수 있습니다. |
| DELETE | `/api/geo/routes/<id>` | `edit_settings` 필요. 경로 즐겨찾기를 뺍니다. |

위치 시트(지도 위젯·디자인 화면)는 결과 목록에 `/api/geo/search`, 주소에 `/api/geo/address`, 즐겨찾기에 `/api/geo/favorites` 를 씁니다. 옛 지도 검색창 전용 엔드포인트는 따로 없습니다. 검색과 역조회는 하나의 조회 문을 거치므로, 해당 능력을 선언한 GIS 입력은 이 경로를 고치지 않고도 쓰입니다.

---

## 장치 바인딩 { #device-binding }

"바인딩"은 장치(센서 또는 액추에이터)를 공간 슬롯 — 구역 폴리곤, 시설 피팅, 센서 역할 등 — 에 연결하는 것입니다. 바인딩은 이력을 갖는 독립 객체입니다: 하나를 끊어도 행은 지워지지 않고 남습니다(감사 목적). 쓰기 작업은 `edit_settings`가 필요합니다.

공통 필드(`spatial_kind`, `spatial_id`, `role`, `device_id`, `device_kind`, `channel_id`, `measurement_id`)는 아래 **상세**를 참고하세요.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/binding?spatial_kind=&spatial_id=&role=` | 한 슬롯의 현재 바인딩과 과거 이력. 응답: `{ok, bindings, history}` (`history`는 끝난 것만). `spatial_kind`나 `spatial_id`가 빠지면 `400`. |
| POST | `/api/geo/binding` | 비어 있는 슬롯에 장치를 묶습니다. 이미 묶여 있으면 `409 {conflict: true}`, 알 수 없는 장치/도형이면 `400`. |
| PUT | `/api/geo/binding` | 슬롯의 장치를 교체합니다 — 기존 바인딩을 끝내고(이력에 남김) 새 바인딩을 한 번에 만듭니다. |
| GET | `/api/geo/binding/unbound?kinds=&facility_uuid=&map_uuid=` | 아직 아무 장치도 묶이지 않은 슬롯 목록(빈 구역 폴리곤, 장치를 잃어버린 시설 피팅 등) — "무엇을 배선해야 하는지" 화면용입니다. `kinds`는 항상 구체적인 공간 종류로 좁혀서 써야 합니다. |
| DELETE | `/api/geo/binding/<binding_uid>` | 바인딩을 끊습니다(`valid_to` 설정, 행은 유지). 본문/쿼리: `reason`(기본값 `unbound`). 존재하지 않는 id면 `404`. |

### 상세: 바인딩 필드 { #details-binding-fields }

- `spatial_kind`: `shape` \| `fitting` \| `actuator` \| `sensor_role` \| `weather`.
- `spatial_id`: 슬롯 식별자. `spatial_kind=shape`인 경우 저장된 `GeoShape.unique_id` 또는 아직 저장되지 않은 클라이언트 측 `node_id` 둘 다 받으며, 서버가 알아서 해석합니다(저장 전 식별자 조회가 한 지도 안에서만 돌도록 `map_uuid`도 함께 보내세요).
- `role`: 슬롯의 용도(`marker`, `area`, `actuator`, `sensor` 등). 도형 슬롯의 경우 role은 그 도형 자체의 `type`에서 서버가 파생합니다 — 클라이언트가 보낸 값은 도형에 한해 신뢰하지 않습니다. 장치를 맬 자리가 아닌 종류의 도형은(구역 폴리곤과 위치 마커만 가능합니다) 그대로 거절됩니다.
- `device_id`: `<device_uuid>::<channel>` 접미사를 받을 수 있으며, 분리되어 `channel_id`가 됩니다.
- `device_kind`는 클라이언트가 보내도 서버에서 항상 다시 검증/해석됩니다.


바인딩 응답의 시각(예: 바인딩이 끝난 시각)은 장치가 묶인 자리의 시간대 오프셋을 가진 ISO 8601 이므로, 표시되는 날짜는 그 자리의 날짜입니다.

---

## 장치 위치·목록·상세 { #device-location-lists-detail }

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/device/location` | 장치의 마커를 지도 위에 배치·이동·해제합니다 — 장치 위치를 쓰는 단일 게이트웨이이며, 장치 자체의 좌표 컬럼에는 절대 쓰지 않습니다. 그래서 장치의 위치는 항상 그 장치의 마커를 찾아 파생된 값입니다. 다른 지도 편집 쓰기와 마찬가지로 `edit_settings`가 필요합니다. 본문: `{unique_id, type, lat, lng, map_uuid?, channel_id?, aim?}` — `type`은 `input\|output\|pid\|trigger\|conditional\|device\|function\|custom\|generic_function\|camera` 중 하나이고, `channel_id` 대신 `unique_id`에 `::<channel>` 접미사를 붙여도 됩니다. `aim`은 카메라 마커가 바라보는 방향을 정합니다: `{heading_deg, tilt_deg?, mount_height_m?}` (`heading_deg` 0~360은 필수, `tilt_deg`는 허용 범위 안이어야 하고, `mount_height_m`은 0 이상이어야 하며, 모르는 키는 거부됩니다). 잘못된 `aim`은 `400`으로 실패하며, 배치된 마커가 없는 상태(`map_uuid`·좌표 없음, 예: 배치 해제)에서 보낸 `aim`도 조용히 무시하지 않고 `400`으로 거부합니다. `map_uuid`를 생략했는데 좌표가 있으면 지도를 추론합니다 — 그 장치가 이미 배치된 지도, 아니면(아직 어디에도 배치되지 않았고 시스템에 지도가 딱 하나뿐이면) 그 지도를 씁니다. 지도가 여러 개인데 기존 배치가 없으면 추측하지 않고 `400`("Select a map to place this device on.")으로 거부합니다. 지도가 정해지면 그 장치의 마커를 배치(갱신)하고 소속 구역을 파생시킵니다. 성공 시 데몬에 해당 장치의 설정 재적용을 최선노력으로 요청합니다(위치가 바뀌며 타임존이 달라졌을 때 즉시 반영되도록). 그런 장치가 없으면 `404`, 장치나 `map_uuid`가 가리키는 지도가 호출자에게 부여된 범위 밖이면 `403`. 응답: `{ok, message, overlay_id}`. |
| GET | `/api/geo/devices?map_uuid=&device_ids=&include_all=` | 지도에 배치 가능한 장치 목록. 응답: `{ok, devices, all_measurements_map}`. 조건부(304) 응답을 지원합니다. |
| GET | `/api/geo/inputs` | 센서 피팅 바인딩 화면용 채널 단위 평면 목록(`DeviceMeasurements`) — 활성화된 입력만 나오고, 항목마다 장치·채널과 환산된 단위가 붙은 라벨을 함께 담습니다. |
| GET | `/api/geo/outputs` | 액추에이터 피팅 바인딩 화면용 `Output` 평면 목록. 출력마다 종류와 인터페이스가 함께 실립니다. |
| GET | `/api/geo/device/<device_uuid>/detail` | 장치 모달 전체 데이터: 식별 정보, 소속 영역, 제어 방식(on/off, value, PWM, 3방향 — 3방향은 짝지은 개폐 액추에이터와 스스로 위치를 잡는 값 출력(Matter 창문 커버링 등)에 해당), 채널, 복합장치의 하위 장치, 런타임 정보(경과시간/마지막 작동시간/대기 중인 예약). `?channel=`(기본값 `0`)로 런타임 수치를 어느 채널에서 볼지 정합니다. 카메라이면 대신 `camera` 항목(최근 사진·촬영 주소, 녹화 유무, AI 열람 허용 여부, 바라보는 방향·화각, 카메라 시간대)과 녹화 보기용 `records_html` 이 담기며, `view_camera` 권한과 카메라의 그룹 범위가 필요합니다. |
| POST | `/api/geo/link_status` | 지도 배지용 배터리/RSSI 일괄 조회. 본문: `{ids: [...]}` (최대 100개). 배터리나 통신품질이 `null`이면 그 값을 들고 있는 채널이 없다는 뜻입니다 — 이때 배지는 0%로 그리지 않고 아예 그리지 않습니다. |
| POST | `/api/geo/device/split-apply` | 구역을 여러 조각(스트립/격자)으로 나누고 조각마다 장치 마커 도형을 만들어, 그 조각 안에 있는 장치 마커에 자동으로 배정합니다. `edit_plots` 필요. `name`으로 이름 기준을 정하고, `device_kind`로 어느 종류의 장치가 조각을 차지할 수 있는지 좁힐 수 있습니다 — 비우면 전 종류가 후보라 마커가 섞인 지도에서는 대부분 애매함으로 남습니다. 서버는 미리보기가 보여준 폴리곤을 믿지 않고 같은 파라미터로 기하를 다시 계산합니다. 그 분할 파라미터와 *미리보기* 엔드포인트(아래 `GET /api/geo/plot/split-preview`)를 구획 분할기와 공유합니다 — 조각이 장치가 되든 구획이 되든 기하 계산 자체는 같기 때문입니다. 응답: `{ok, created, info, assigned, unassigned, message?}`이며, `message`는 안에 장치가 하나도 특정되지 않은 조각이 몇 개인지 알려줍니다. |

---

## 구역 { #zones }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/zone/<zone_uuid>/contents` | 구역의 "[환경·제어]" 모달용 장치 인벤토리(구역 안 센서/출력/함수). 서버 캐시 30초. |
| GET | `/api/geo/zone/<zone_uuid>/allocation?on=YYYY-MM-DD` | 구역 면적이 산하 구획들에게 어떻게 나뉘는지(구획별 면적/비율 + 미배정 잔여). 구획이 겹치면 합이 100%를 넘을 수 있으며 `overlaps`로 표시됩니다. |
| GET | `/api/geo/zone/<zone_uuid>/output_history?output_id=<uuid>&hours=` | 아래 `GET /api/geo/output/<uuid>/history`의 예전 별칭입니다. 경로의 구역은 존재 확인에만 쓰이고, 이력 자체는 `output_id`로만 조회합니다. |
| POST | `/api/geo/zone/<zone_uuid>/photo` | 구역 대표 이미지 업로드 (multipart `photo`). |
| POST | `/api/geo/zone/<zone_uuid>/rep_key` | 구역의 "대표" 측정값을 설정/해제합니다. |
| POST | `/api/geo/zone/<zone_uuid>/hidden_rows` | 본문: `{card, keys}` — 이 구역에서 숨길 상태 카드 행. |
| POST | `/api/geo/zone/<zone_uuid>/output_order` | 본문: `{order}` — 구역 장치 목록의 표시 순서를 저장합니다. |
| POST | `/api/geo/shape/<shape_uuid>/description` | 부지 또는 구역의 자유 서술(2000자 이하). |

---

## 부지 { #sites }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/site/<site_uuid>/contents` | 부지 안의 장치 인벤토리(시설 피팅 액추에이터는 제외 — 그건 부지가 아니라 소속 시설에 속합니다). |
| GET | `/api/geo/site/<site_uuid>/summary?force=` | 부지의 상태/오늘 할 일/노트 요약. 30초 캐시(`force=1`이면 무시). |
| GET | `/api/geo/site/<site_uuid>/weather` | 현재 지정된 기상 관측 장치와 예보 출처. 응답: `{selected, source, candidates, forecast: {selected, candidates, calibration?}}` — `forecast.selected` 는 지정 순서(우선순위), 후보마다 `kind`(`hourly`/`daily`)·`distance_km`. `forecast.calibration` 은 대지에 지정된 예보 출처가 있을 때만 실리며, 대지의 예보 보정 방식(`off`/`applied`/`collecting`)과 변수별 보정값, 최근 보정 이벤트, 미확인 건수를 담습니다. |
| POST | `/api/geo/site/<site_uuid>/weather` | 본문: `{device_ids?: [...], forecast_ids?: [...], cal_mode?: "auto"\|"on"\|"off", cal_ack?: true}` — 하나 이상의 키가 있어야 하고, 준 키만 바꿉니다(빈 배열 = 지정 해제). `forecast_ids` 는 트윈·지도 날씨·AI 가 함께 읽는 대지 예보 출처이며 순서가 우선순위입니다. `cal_mode` 는 대지의 예보 보정 방식을 정합니다. `cal_ack` 는 그 대지의 미확인 보정 이벤트를 확인 처리합니다. |

---

## 시설 { #facilities }

"시설"은 외피(치수·자재)를 갖고 센서·액추에이터가 묶인 구조물(온실, 축사 등)입니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/facility/list?geo_id=<map_uuid>` | 모든 시설, 지도 하나로 범위를 좁힐 수 있습니다. 각 항목에 `rep_key`와 외곽 도형이 포함됩니다. |
| GET | `/api/geo/facility/choices` | 시설 편집기의 센서 연결 선택지: `choices_input`·`choices_function`·`meas_id_slug`·`input_devices`·`function_devices`(장치와 그 채널). |
| GET | `/api/geo/facility/<facility_uuid>` | 시설 전체 데이터: 외피, 장치 바인딩, 3D 형상·표시 옵션, 베이, 마지막으로 계산된 용량. |
| POST | `/api/geo/facility` | 생성 또는 수정(본체·외피 스펙·베이를 하나의 트랜잭션으로 원자적 처리). 본문: `facility_uuid?`(생성 시 생략), `geo_id`(필수), `outer_geometry`(GeoJSON 지오메트리, 생성 시 필수), `name`, `preset`, `structure`, `bay_count`, `geometry_3d: {span_width_m, length_m, eave_height_m, ridge_height_m, spacing_m, roof_type}`, `envelope`(피복 층과 측창·천창·커튼 설정), `actuators`, `fittings`, `bays`, `notes`. `?include=facility,integration`(또는 본문 `include`)를 붙이면 저장된 기록을 같은 응답으로 돌려받습니다. `facility` 는 `GET /api/geo/facility/<facility_uuid>` 본문, `integration` 은 `…/integration` 본문과 같습니다. 붙이지 않으면 응답은 그대로입니다. |
| PATCH | `/api/geo/facility/<facility_uuid>` | 저장된 시설의 한 묶음만 저장하고 나머지는 저장된 그대로 둡니다. 본문: `{section, data}`. `section` 은 `fittings`(`fittings`·`actuators`·`view_options`, 목록만 보내면 `fittings`), `envelope`(외피 객체), `spec`(`name`·`preset`·`structure`·`bay_count`·`geometry_3d`·`notes`·`layout`·`bays`), `position`(`geo_id`·`outer_geometry`·`site_shape_uuid`·`geometry_3d`), `connections`(`weather_bindings`·`groups`·`view_options`) 중 하나입니다. `geometry_3d`·`view_options` 는 저장된 값 위에 합치고, 나머지 필드는 바꿉니다. 묶음 밖의 필드는 거절합니다(`400`). 저장 경로와 응답은 위 POST 와 같습니다(`include` 포함). |
| POST | `/api/geo/facility/<facility_uuid>/clone` | 시설을 복제하며 장치 바인딩은 초기화합니다(복제본은 원본의 배선을 물려받지 않습니다). 복제본은 원본 위가 아니라 옆에 놓입니다. |
| DELETE | `/api/geo/facility/<facility_uuid>` | 본문/쿼리: `confirm_name`이 현재 시설명과 일치해야 합니다. 외곽 도형과 베이 도형도 함께 지워집니다. |
| POST | `/api/geo/facility/compute` | 저장 없이 주어진 스펙에 대한 공학 계산 미리보기(면적/체적/난방·냉방 부하/환기량). 본문은 저장과 같은 모양 — `geometry_3d`, `envelope`, `bay_count`, `structure`, 있으면 `outer_geometry`/`fittings`/`actuators`. 수치는 1차 산정 참고치(±5~10%)이며 면책 문구가 함께 옵니다. 계산 모듈이 없으면 `501`. 시설 모형이 있으면 응답에 모형 값이 더해집니다. 본문에 `layout` 이 없으면 `layout_draft`(지금 폼을 읽은 모형 또는 저장된 모형), 있으면 `layout_errors`(`{code, path, message}`)와 유효할 때 `layout_compiled`, `layout_zones`, `outer_geometry`, `center`, `location_changes` 입니다. 아무것도 쓰지 않습니다. |
| GET | `/api/geo/facility/<facility_uuid>/integration` | 통합 센서/액추에이터 바인딩 뷰 — 환경 코디네이터 자신이 읽는 것과 같은 데이터이며, 외피·환기 개구부·계산된 용량이 함께 옵니다. |
| GET | `/api/geo/facility/<facility_uuid>/wind?speed=&dir=&pct=` | 자연환기 풍압 시뮬레이션. `speed`=풍속 m/s(기본 3.0), `dir`=기상 풍향 0~359°(기본 0), `pct`=개구율 0~100(기본 100). 유효 환기횟수(ACH), 유입·유출량, 개구부별 유량, 액추에이터별 풍향 가중치를 반환합니다. |
| POST | `/api/geo/facility/<facility_uuid>/apply` | 시설에 묶인 액추에이터에 명령을 보냅니다. 본문: `{horizon, commands: [{kind, action, pct?}, ...]}`, `action`은 `off`/`on`/`set` 중 하나. `horizon`(`now`/`1h`/`6h`)은 예약이 아닙니다 — 명령은 즉시 나가고, 이 값은 시뮬레이션 구간만 정합니다. `set`은 그 출력이 실제로 지원하는 방식(아날로그 값, PWM, 시간 지정 on/off)으로 바뀌며, 묶인 출력이 없는 `kind`는 요청 전체를 실패시키지 않고 `failed`에 담깁니다. VEE(가상 실행 엔진) 기능 플래그가 켜져 있으면 먼저 어드바이저리 사전 시뮬레이션을 돌리며, 실제 명령 전달은 어느 경우든 데몬을 통합니다. |

생성·복제·삭제·계산·실행에는 `edit_settings`가 필요하고, 조회 엔드포인트는 로그인만 필요합니다. 실행은 그 시설에 대한 조작 권한도 함께 필요합니다. 명령과 점검은 시설에 아직 연결돼 있는 장치에만 닿습니다 — 끊긴 연결은 건너뜁니다. 명령이 닿을 출력 중 하나라도 내가 속하지 않은 [사용자 그룹](../Configuration-Settings.md#groups)으로 제한된 장치의 것이면 요청 전체를 거절하며(`403`) 아무것도 보내지 않습니다.

시설의 실시간 상태 조회/제어(실시간 액추에이터 상태, 안전 범위 설정값, 수동 제어, 비상정지)는 **다른 URL 접두사를 쓰는 별도 API 계열**입니다 — 아래 [시설 실시간 제어](#facility-runtime-control-apiaotfacility-apiaotcoordinator)를 참고하세요.

### 시설 3D 모델 에셋 { #facility-3d-model-assets }

시설의 기본 파라메트릭 형상 대신 붙일 수 있는 재사용 3D 모델(기본 도형 또는 가져온 `.glb`/`.gltf` 파일)입니다. 조회는 로그인만 필요합니다. 생성·수정·삭제·미리보기 다시 만들기와 모델 부착·해제에는 `edit_settings` 가 필요하고, 부착·해제는 그 시설이 호출자의 접근 그룹 안에 있어야 합니다(아니면 `403`). 목록/생성은 `owner_user_id = current_user.id`로 범위가 좁혀집니다(조회/수정/삭제/부착은 id로 직접 접근 시 소유자 검사가 없습니다).

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/model_assets?kind=&tag=` | 현재 사용자의 모델 에셋 목록. |
| POST | `/api/geo/model_assets` | 생성. JSON 본문 또는 멀티파트(`kind=imported_gltf`면 `file` 필드 필수). 필드: `name`, `kind`(기본값 `primitive`), `spec_json`, `authored_unit`(기본값 `m`), `tags`, `notes`. 업로드 파일: 25MB 이하, 허용된 확장자만, `.glb`는 매직바이트(`glTF` 헤더) 검증. 생성 후 미리보기 이미지 렌더링을 트리거합니다. |
| GET | `/api/geo/model_assets/<asset_uuid>` | 에셋 하나 조회. 없으면 404. |
| PUT | `/api/geo/model_assets/<asset_uuid>` | `name`/`spec_json`/`authored_unit`/`tags`/`notes`/`sort_order` 수정(본문에 있는 키만 반영). 미리보기를 다시 렌더링합니다. |
| DELETE | `/api/geo/model_assets/<asset_uuid>` | 에셋 행과 디스크 파일을 삭제합니다. 아직 참조하는 시설이 있으면 `409`(`referencing_facilities` 포함). |
| POST | `/api/geo/model_assets/<asset_uuid>/regenerate_preview` | 썸네일을 강제로 다시 렌더링합니다. |
| POST | `/api/geo/facility/<facility_uuid>/attach_model` | 시설에 모델 에셋을 붙입니다(`render_mode='asset'`). 본문: `{asset_uuid, transform?}`(`transform` 기본값: 위치·회전 항등, 스케일 1). |
| DELETE | `/api/geo/facility/<facility_uuid>/attach_model` | 부착을 해제합니다(`render_mode`가 `parametric`으로 돌아감). |

### 시설 커미셔닝 { #facility-commissioning }

설치 후 검증: 시설 액추에이터에 대해 자동 점검을 돌린 뒤, 액추에이터별로 사람이 판정을 내립니다. 결과 조회를 제외하면 `edit_settings`가 필요합니다. 점검은 메모리에만 보관되므로 재시작하면 진행 중인 점검은 사라집니다. 측정 단계는 주기적인 센서 값을 넣어 주어야 넘어가는데 지금은 그것을 공급하는 곳이 없어서, 시작한 점검은 첫 기준선 단계에 머물고 액추에이터별 결과가 나오지 않으며 판정도 아직 제출할 수 없습니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/facility/<facility_uuid>/commissioning/start` | 본문: `{actuator_ids?}`(생략 시 시설의 모든 액추에이터). 응답: `{ok, check_id, actuator_count}`. 시설이 없으면 `404`, 점검할 대상이 없으면 `400`. |
| GET | `/api/geo/facility/<facility_uuid>/commissioning/<check_id>` | 점검 상태/결과를 폴링합니다. 로그인만 필요, 추가 권한 없음. 점검이 다른 시설 소속이면 `403`, 없으면 `404`. |
| POST | `/api/geo/facility/<facility_uuid>/commissioning/<check_id>/verdict` | 본문: `{actuator_id, verdict: 'ok'\|'sensor'\|'device'\|'external'\|'skip', note?}`. 판정이 응답의 `actions` 목록으로 돌아오는 후속 조치를 결정합니다: `ok`는 캘리브레이션 기준값 등록, `sensor`는 센서 신뢰불가 표시와 점검 구간 데이터 제외, `device`는 제어 게인 상한 하향과 경보 등록, `external`은 점검 구간 데이터 제외만, `skip`은 아무것도 하지 않습니다. 데이터 제외를 뺀 나머지는 시설에 기록됩니다. 판정값이 잘못되었거나 그 액추에이터의 결과가 아직 없으면 `400`. |

---

## 시설 실시간 제어 (`/api/aot/facility`, `/api/aot/coordinator`) { #facility-runtime-control-apiaotfacility-apiaotcoordinator }

여기는 **다른 URL 접두사**(`/api/geo/`가 아닌 `/api/aot/`)를 씁니다 — 시설의 환경 코디네이터가 돌아가기 시작한 뒤의 실시간 쪽: 상태, 안전 범위 설정값, 수동 개입, 비상정지, 이력입니다. 위의 시설과 개념적으로 같은 객체(같은 `facility_uuid`)이며 단지 라우트 계열이 다를 뿐입니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/aot/facility/<facility_uuid>/status?function_uuid=` | 폴링용 경량 상태 배지(약 5초 주기): `{level: 'idle'\|'warn'\|'active'\|'emergency', reasons, active_count, total_count, function_active, function_stale, function_name}`. VPD 편차는 실내 온도·습도로 계산한 공기 VPD로 판정하며, 돌고 있는 코디네이터의 목표가 잎 기준이면 잎 VPD로 판정합니다. |
| GET | `/api/aot/facility/<facility_uuid>/setpoints` | 저장된 **안전 범위** 한계값과 `effective`(제어 루프가 실제로 따르는 실시간 목표 — 이건 여기가 아니라 구획의 프로그램/단계에서 나옵니다). |
| POST | `/api/aot/facility/<facility_uuid>/setpoints` | `edit_settings` 필요. 본문: `guide_t_min_c`/`guide_t_max_c`, `guide_rh_min_pct`/`guide_rh_max_pct`, `temp_min_c`/`temp_max_c`, `humid_min_pct`/`humid_max_pct` 중 아무거나(전부 범위 검증). `target_vpd_kpa`/`target_co2_ppm`을 여기로 보내면 거부됩니다 — 목표는 재배 프로그램을 통해서만 설정합니다. 바뀐 값을 연결된 모든 환경 코디네이터 함수에 반영하고 즉시 재적용을 트리거합니다. |
| POST | `/api/aot/facility/<facility_uuid>/control` | 코디네이터를 건너뛴 단일 액추에이터 수동 제어이며, 안전 게이트 인터락이 함께 걸립니다(예: 풍속 안전 게이트가 강제로 닫아둔 창을 열라는 요청은 거부). `edit_settings` + 시설 스코프 필요. 본문: `{slot_key, action: 'on'\|'off'\|'set', percent?, reason?}`. on/off 장치에 `set` 으로 퍼센트를 주면 60초 주기 안의 비례 작동시간으로 바뀝니다(5% 미만은 끔). 게이트가 막으면 `400`, 명령이 장치에 닿지 못했으면 `502`. 내가 속하지 않은 사용자 그룹으로 제한된 장치의 출력이면 아무것도 보내기 전에 거절합니다(`403`). |
| POST | `/api/aot/facility/<facility_uuid>/estop` | 비상정지 — **출력만이 아니라 환경 제어 자체를 멈춥니다.** 이 시설을 제어하며 돌아가고 있는 환경 코디네이터가 있으면 그 코디네이터의 긴급 정지 명령을 씁니다: 모든 액추에이터를 안전값으로(안전값이 없으면 끔) 보내고, 코디네이터의 다음 주기를 60초 붙잡아 곧바로 장비를 다시 움직이지 못하게 합니다. 붙은 코디네이터가 없거나 꺼져 있을 때 — 또는 그중 하나라도 정지를 확인해 주지 않을 때 — 만 출력을 직접 안전한 사전 설정 상태로 보내는 경로로 물러섭니다(난방/환기/팬/CO2/관수/조명 끔, 보온커튼 전개, 차광커튼 개방). 이 대체 경로에서는 지금 이 시설에 묶여 있는 장치만 명령을 받습니다. 본문: `{confirm: "STOP"}`(정확히 이 문자열이어야 함). `edit_settings` 필요. 응답은 어느 경로로 갔는지와 함께 적용/실패 대수, 코디네이터별·장치별 결과를 냅니다. 액추에이터나 코디네이터 중 하나라도 닿지 못하면 `ok` 가 **아닙니다**. |
| GET | `/api/aot/facility/<facility_uuid>/runtime` | 무거운 실시간 스냅샷: 작동 이력을 포함한 액추에이터 상태, 저장된 표시 순서, 실내외 센서, 베이, 구획(예정된 것 포함), 베이별 용량. on/off 장치에는 평소치(최근 7일 일평균, 오늘 제외)도 함께 오며 작동 이력은 120초 캐시입니다. 센서값은 코디네이터가 돌고 있으면 그쪽 사이클 스냅샷에서, 아니면 배경에서 갱신되는 캐시(20초)에서 오므로 첫 호출은 센서가 아직 채워지는 중일 수 있습니다. `indoor`에는 `vpd_kpa`(센서가 자기 VPD를 내면 그 값, 아니면 계산값), `vpd_air_kpa`(온도·습도로 계산한 공기 VPD)가 실리고, 돌고 있는 코디네이터의 스냅숏일 때만 `leaf_temp_c`, `vpd_leaf_kpa`(엽온을 실제로 잰 때만), `vpd_target_basis`, `vpd_target_on`이 더해집니다. 조건부(304) 응답 지원. |
| GET | `/api/aot/facility/<facility_uuid>/env_summary` | 코디네이터가 마지막 주기에 데몬에 저장해 둔 요약(시계열 조회 없이 단일 행만 읽는 저렴한 호출). 응답이 낡았는지 여부와, 그 판정에 실제로 쓴 기준(제어 주기의 3배, 최소 300초)도 함께 냅니다. |
| GET | `/api/aot/facility/<facility_uuid>/env_week?bay=&days=` | 일별 환경 추이 시계열(기본 7일, 1~31). 10분 캐시. 그린 구간(시작·끝 날짜)을 시설 자신의 시간대로 함께 냅니다. |
| GET | `/api/aot/facility/<facility_uuid>/actuator_history?slot_key=&hours=` | 액추에이터 하나의 작동 이력(퍼센트/듀티 시계열, 없으면 on/off 지속시간으로 대체). `hours` 기본 24, 1~168로 제한. |
| GET | `/api/aot/facility/<facility_uuid>/overview?fresh=` | 지도 팝업이 여러 요청을 한꺼번에 쏘지 않도록 status + env_summary + info + irrigation + 기상 위험 + 프로그램의 한계 + 부지 + 영역 상태 + 대표값 + 숨김행 + 구획 GDD/DLI를 한 번에 묶어 반환합니다. 30초 캐시 + 단일실행 락(`fresh=1`이면 무시). |
| POST | `/api/aot/facility/<facility_uuid>/function_state` | 본문: `{action: 'activate'\|'deactivate'}` — 연결된 환경 코디네이터 함수를 켜고 끕니다. `edit_controllers` + 스코프 필요. |
| GET | `/api/aot/facility/<facility_uuid>/info` | 지도 팝업용 대표 사진/설명/치수. |
| POST | `/api/aot/facility/<facility_uuid>/info` | 본문: `{description}`(2000자 이하). `edit_settings` 필요. |
| POST | `/api/aot/facility/<facility_uuid>/photo` | 대표 사진 업로드(멀티파트, png/jpg/jpeg/gif/webp). `edit_settings` 필요. |
| GET | `/facility_photo/<filename>` | 업로드된 시설 사진을 서빙합니다(로그인 필요, 경로 탈출 방지). |
| POST | `/api/aot/facility/<facility_uuid>/rep_key` | 시설의 대표 측정값을 설정/해제합니다. 매핑된 도형이 없으면 `422`. `edit_settings` 필요. |
| POST | `/api/aot/facility/<facility_uuid>/hidden_rows` | 위 구역 버전과 같은 형태를, 시설에 대해. `edit_settings` 필요. |
| POST | `/api/aot/facility/<facility_uuid>/actuator_order` | 본문: `{order: [slot_key, ...]}`. `edit_settings` 필요. |
| GET | `/api/aot/facility/<facility_uuid>/bays` | 베이 스코프 선택용 `{ok, bays: [{id, name}]}`. |
| POST | `/api/aot/facility/<facility_uuid>/bay_capacity` | 본문: `{bay_id, unit, total}`(`total<=0`이면 해제). `bay_id`는 기존 베이 id 뿐 아니라 시설에 저장된 평면의 구역 id 도 받습니다 — 어느 쪽이든 총량은 그 구역에 함께 저장되어 이후 나누거나 합칠 때 그대로 따라갑니다. `edit_settings`가 아니라 **의도적으로** `edit_plots`(작기 운영자 권한)를 요구합니다. |
| GET | `/api/aot/facility/<facility_uuid>/calibration_status` | 연결된 코디네이터의 액추에이터별 제어 루프 캘리브레이션 상태와 커미셔닝 상태, 그리고 모델 정확도 점검(온도·습도 오차)이 통과했으면 그 결과까지. |
| GET | `/api/aot/coordinator/<function_uuid>/overview` | 환경 코디네이터 설정 페이지 머리말: 어느 시설을 제어하는지, 그 시설의 활성 구획과 프로그램, 이 시설에 실제로 있는 액추에이터 종류(없는 장비를 설정하고 있다는 것을 화면이 말할 수 있게), (같은 시설에 비활성 중복 코디네이터가 있으면) `other_coordinator` 경고. |
| GET | `/api/aot/coordinator/<function_uuid>/actuators` | 이 코디네이터가 제어할 수 있는 액추에이터, 현재 비활성화된 것(`disabled_actuators` 옵션), 그리고 더 이상 실재 장치로 해석되지 않는 낡은 비활성화 항목. 여러 층짜리 시설의 위층 장치는 이 목록에서 빠집니다 — 코디네이터는 그 장치를 움직이지 않습니다. 코디네이터가 한 구역으로 범위가 잡혀 있으면 그 구역의 장치만 나옵니다. |

---

## 재배 프로그램 { #cultivation-programs }

"프로그램"은 구획이 따라가는 재사용 가능한 생육단계 템플릿(단계, GDD/DLI 목표, 관수·시비 일정)입니다. 쓰기 작업은 `edit_plots`가 필요합니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/programs?subject=&kind=&tab_id=` | 구획이 쓸 수 있는 프로그램 목록. `subject`는 `crop`도 별칭으로 받습니다. 정렬은 대상(subject) → 품종 순입니다. |
| GET | `/api/geo/program/<program_uuid>` | 단계 목록까지 포함한 프로그램 전체. |
| POST | `/api/geo/program` | 생성. 본문: `name`, `subject`/`crop`, `kind`(기본값 `vegetation`), `stages`, `photosynthesis`, `target_defs`, `resource_defs`, `notes`, 또는 내장 템플릿에서 시작할 `template_key`. 템플릿의 단계·목표는 *복사*되므로, 나중에 템플릿이 바뀌어도 만든 프로그램에는 영향이 없습니다. 항상 `source: 'user'`로 저장됩니다. 각 단계에 `size: {height_cm, width_cm}`(그 단계 끝의 식물 크기, 0 초과 10000 이하, 비우면 미설정)를 넣을 수 있습니다. `size` 없이 보낸 단계 목록은 이미 저장된 크기를 유지합니다. |
| POST / PUT | `/api/geo/program/<program_uuid>` | 수정. 내장/외부 프로그램은 내용 수정을 거부합니다 — 먼저 복제하세요(아래). `tab_id`만 있는 요청은 내장 프로그램에도 허용됩니다(탭 이동은 내용 수정이 아니므로). AI 에이전트가 제어가 실제로 읽는 항목(단계, 목표 항목 정의, 목표 곡선, 광합성 상수)을 쓰면 `source`가 `ai`로 바뀌고 기존 검토 이력이 지워지며, 그 상태의 프로그램은 누군가 검토하기 전까지 제어에 쓰이지 않습니다. 이름·설명·탭만 고치는 수정은 여기에 걸리지 않습니다. |
| DELETE | `/api/geo/program/<program_uuid>` | 아직 참조하는 구획이 있으면 거부됩니다. |
| POST | `/api/geo/program/<program_uuid>/clone` | 내장/외부 프로그램을 수정하는 유일한 방법 — 편집 가능한 사본으로 복제합니다. 본문에서 `name`, `subject`/`crop`, `kind`, `variety`, `stages`, `target_defs`, `photosynthesis`, `targets_methods`, `notes`, `tab_id`를 덮어쓸 수 있고, 사본은 원본의 탭이 아니라 넘긴 탭(안 넘기면 기본 탭)에 놓입니다. 참고용으로 `derived_from`을 기록합니다(살아있는 연결은 아님). |
| GET | `/api/geo/program-templates` | 내장 시드 템플릿 카탈로그(DB에 저장되지 않음). 항목마다 단계 수, 목표가 실려 있는지, 그리고 넓게(카테고리 하나와 그 소속 대상들) 시작하는 것인지 특정 대상 하나로 시작하는 것인지를 함께 알려줍니다. |
| GET | `/api/geo/target-methods` | 프로그램의 단계별 고정값 대신 목표로 쓸 수 있는 `Method`(시간축 곡선) 컨트롤러 목록. 새 곡선은 여기서 만들지 않고 별도 화면에서 그립니다. |
| GET | `/api/geo/target-measurements` | 목표가 바인딩될 수 있는 측정값 어휘와, 모든 종류의 고정 목표 항목 — 저장하기 전에 다른 종류의 항목 목록을 화면에서 미리 보여줄 수 있습니다. 바인딩은 선택입니다: 측정값이 뒤에 없는 목표는 표시 전용으로 남습니다. |
| GET | `/api/geo/coordinator/<function_uuid>/plot-targets?on=YYYY-MM-DD` | 환경 코디네이터 함수가 지금 따르는 구획과 그 단계 목표를 읽기 전용으로 보여줍니다 — 실제 제어가 쓰는 것과 같은 코드 경로로 계산하므로 여기서 표시되는 값과 실제 동작이 어긋날 수 없습니다. 지금 사용자가 기준 구획을 지정할 수 있는지도 함께 알려주므로, 그 버튼은 실제로 통하는 경우에만 나타납니다. |
| POST | `/api/geo/coordinator/<function_uuid>/reference-plot` | 본문: `{plot_uuid}`(빈 문자열이면 해제). 간작 등으로 겹치는 구획이 여럿일 때 코디네이터가 기준으로 삼을 구획을 고정합니다. 없는 구획이면 `404`. 값을 복사해 두지 않으므로, 제어는 다음 사이클부터 그 구획의 단계 목표를 따릅니다. |

---

## 재배 구획

"구획"은 땅 또는 시설 베이 한 곳에서의 한 작기 — 그 자체의 단계 타임라인·목표·일정을 가지며, 따르고 있는 공유 프로그램과는 독립적입니다. 쓰기 작업은 `edit_plots`가 필요합니다.

### 목록·상세 { #listing-detail }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/plots?map_uuid=&on=&include_ended=&include_planned=&facility_uuid=` | 구획 목록. 기본은 한 지도의 활성 구획만; `include_ended`/`include_planned`로 범위를 넓힙니다. `map_uuid`를 생략하면 지도 전체를 아우르는 "운영" 뷰가 됩니다. `visual=1` 을 붙이면 지도 작물 레이어용 구획별 3D 작물 데이터(식물 크기·심는 배치)도 함께 옵니다. 붙이지 않으면 목록은 그대로입니다. |
| GET | `/api/geo/plot/<plot_uuid>` | 구획 하나의 상세(대기 중인 단계 전환이 있으면 먼저 자동 승인). `can_edit`, `can_design`, 그 구획 자체의 다가오는 장치 일정을 포함합니다. |
| GET | `/api/geo/plot/<plot_uuid>/contents` | "[환경·제어]" 모달 인벤토리 — 장치를 구획 안(plot), 구획까지 닿는 관수(irrigation), 장치 종류별 최근접 대체(nearest)로 분류합니다. 자체 폴리곤이 없는 시설 기반 구획은 베이 스코프 변형을 쓰며, 구획이 위층 구역에 속하면(환경제어 대상이 아님) `control_upper_floor`도 함께 담깁니다. 30초 캐시. |
| GET | `/api/geo/plot/<plot_uuid>/resource_usage?days=` | "[현황]" 카드용 관수 작동시간/용량. `days` 1~30. |
| GET | `/api/geo/plot/<plot_uuid>/env_series` / `/env_week?days=&end=&stage=&unit=` | 구획 자신의 타임존 기준 환경 추이 시계열. `stage=<key>`를 주면 `days`/`end` 대신 그 단계의 기간을 씁니다. |
| GET | `/api/geo/plot/<plot_uuid>/sensors` | 이 구획이 현재 참조하는 장치들(저장값이 아니라 파생값). |
| GET | `/api/geo/zone/<zone_uuid>/allocation?on=` | [구역](#zones) 절 참고 — 구역 관점에서 본 산하 구획들의 면적 배분. |
| POST | `/api/geo/plots/history` | "여기 예전에 뭘 심었었나" — 주어진 도형과 기하가 겹치는 과거 구획(작물 순환/연작피해 확인용). 본문: `plot_uuid`, `zone_uuid`, 원시 `geometry` 중 하나, 그리고 유추할 수 없으면 `map_uuid`. |

### 생애주기 & 단계 { #lifecycle-stage }

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/plot` | 생성(`unique_id` 없음) 또는 수정(있으면 — 부분 저장, 준 필드만 바뀜). `feature`(GeoJSON) 또는 `facility_uuid`(+`bay_id`) 중 하나가 필요하고, `map_uuid`/`geo_id`는 `facility_uuid`를 주지 않을 때만 필요합니다(시설이 자기가 어느 지도에 있는지 이미 알고 있습니다). 본문에 `layout`(심는 배치: 두둑 간격, 두둑당 줄 수, 줄 간격, 포기 간격, 줄 방향, 가장자리 여백)을 넣을 수 있습니다. `null` 이면 지우며, 직접 그린 영역이 있는 구획에만 적용됩니다. 종료된 구획의 배치는 바꿀 수 없습니다. 저장으로 구획이 내 그룹 밖의 시설·지도에 놓이거나 그리로 옮겨지면 `403` 과 `reason_code: group_scope` 로 거부됩니다. |
| GET | `/api/geo/plots/visual-timeline?map_uuid=` | 읽기 전용. 한 지도의 구획별 식물 크기 일정으로, 지도의 작물 3D 레이어 날짜 슬라이더에 쓰입니다. `map_uuid` 가 없으면 `400`. |
| POST | `/api/geo/plot/<plot_uuid>/layout-preview` | `edit_plots` 필요. 본문: `{layout}`. 저장하지 않고, 그 심는 배치였을 때의 구획 3D 작물 데이터를 돌려줍니다. 배치가 올바르지 않으면 `400`, 구획이 없으면 `404`. |
| GET | `/api/geo/plot/<plot_uuid>/work-paths` | `edit_plots` 필요. 그 구획에 저장된 작업 경로. **실험 기능.** |
| POST | `/api/geo/plot/<plot_uuid>/work-paths` | `edit_plots` 필요. 구획의 작업 경로를 저장합니다(기존 경로 id 를 주면 덮어씀). 구획마다 최대 50개. **실험 기능.** |
| DELETE | `/api/geo/work-path/<path_uuid>` | `edit_plots` 필요. 저장된 작업 경로 하나를 지웁니다. 구획을 지우면 그 경로도 함께 지워집니다. **실험 기능.** |
| GET | `/api/geo/work-paths?map_uuid=` | 한 지도에서 진행 중인 구획들의 저장된 작업 경로로, 지도 위젯이 씁니다. 읽기 규칙은 구획 목록과 같습니다. **실험 기능.** |
| DELETE | `/api/geo/plot/<plot_uuid>` | **완전** 삭제 — 잘못 입력한 것을 지울 때만. 정상적인 작기 종료는 아래 `/end`를 쓰세요. |
| POST | `/api/geo/plot/<plot_uuid>/end` | 작기를 부드럽게 종료합니다(종료일만 설정, 삭제하지 않음). 본문: `{ended_on, reason: 기본값 'harvested'}`. |
| POST | `/api/geo/plot/<plot_uuid>/succeed` | 현재 작기를 끝내면서 같은 자리에 바로 다시 심는 것을 한 번에 처리합니다. 본문: `{ended_on, reason, subject, started_on, program_uuid?, variety?}` — `program_uuid`를 생략하면 기존 프로그램을 물려받고, 명시적으로 `null`을 주면 비웁니다(휴경). |
| POST | `/api/geo/plot/<plot_uuid>/copy` | 과거 작기의 기하를 재사용해 새 구획을 만듭니다(같은 자리에 재정식). 본문: `{started_on, subject}`. |
| POST | `/api/geo/plot/<plot_uuid>/stage` | 단계 전환을 확정합니다 — 이후 모든 단계 계산의 기준일이 되는 값입니다. 본문: `{stage_key, stage_index, started_on, source, note}`. |
| DELETE | `/api/geo/plot/<plot_uuid>/stage` | 마지막으로 확정한 단계 전환을 되돌립니다(행은 남고 취소 표시만 됨). |
| POST | `/api/geo/plot/<plot_uuid>/stage-guidance` | 프로그램의 안내와는 별개로, 이 구획만의 단계별 자유 안내문을 설정합니다. 본문: `{stage_key, guidance}`. |
| POST | `/api/geo/plot/<plot_uuid>/stage-name` | 이 구획에서만 단계 이름을 바꿉니다. 본문: `{stage_key, name}`. stage-guidance와 달리 이미 지난 단계도 이름을 바꿀 수 있습니다. |
| POST | `/api/geo/plot/<plot_uuid>/stage-target` | 이 구획에 한해 단계 목표값을 덮어씁니다. 본문: `{stage_key, target_key, value}` — `value`를 비우면 프로그램 값으로 되돌아갑니다. **화면 표시용이 아닙니다** — 제어는 프로그램의 참조값보다 구획 덮어쓰기 값을 우선해서 읽습니다. |
| POST | `/api/geo/plot/<plot_uuid>/stages` | 공유 프로그램은 건드리지 않고 이 구획에만 커스텀 단계를 추가합니다. 본문: `{name, days, after, guidance}`. |
| DELETE | `/api/geo/plot/<plot_uuid>/stages/<stage_key>` | 구획 전용 단계를 제거합니다. 이미 지난 단계면 거부됩니다. |
| POST | `/api/geo/plot/<plot_uuid>/save-as-program` | 이 구획의 현재 단계 일정을 재사용 가능한 프로그램으로 등록합니다 — 살아있는 연결이 아니라 사본입니다(이 구획은 원래 쓰던 것을 계속 따라갑니다). 본문: `{name, adopt_targets}` — `adopt_targets`는 모호하지 않은 범위 내에서 이 구획의 실측 중앙값을 새 프로그램의 단계별 목표로 채택합니다. |
| POST | `/api/geo/plot/<plot_uuid>/resources` | 구획의 현재 단계에 등록된 자원 함수(예: 관수)를 수동으로 작동시킵니다. 물을 트는 동작이라 단계 전환이나 자동 승인으로는 **절대** 자동 실행되지 않습니다. |

### 일정 { #schedule }

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/plot/<plot_uuid>/schedule` | 단계 경계를 한꺼번에 조정합니다. 본문: `days`(`{stage_key: 일수}`, 기간 기준) 또는 `plan`(`{stage_key: date|null}`, 절대 날짜 기준) 중 정확히 하나. |
| POST | `/api/geo/plot/<plot_uuid>/schedule/shift` | 단계 경계 하나를 상대적으로 옮깁니다. 본문: `{stage_key, days: ±N}` — 저장 시점에 절대 날짜로 변환되므로, 나중에 다시 옮겨도 예전 "+7일"이 뜻했던 날짜 자체는 바뀌지 않습니다. |

### 구역을 구획으로 분할 { #splitting-a-zone-into-plots }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/plot/split-preview?zone_id=&parts=\|strip_width_cm=\|widths_cm=&edge_margin_m=&min_length_cm=&orientation=&angle_deg=` | 도형을 스트립/격자로 나누는 안을 **아무것도 저장하지 않고** 계산합니다 — 분할은 결정적이므로(같은 도형+파라미터 ⇒같은 결과) 미리보기를 따로 저장해 둘 필요가 없습니다. |
| POST | `/api/geo/plot/split-apply` | 본문: 같은 분할 파라미터에 더해 `subject`(필수), `kind`(기본값 `vegetation`), `variety`, `started_on`, `expected_end_on`, `color`, `name`. **클라이언트가 보낸 미리보기 폴리곤을 절대 신뢰하지 않고 같은 파라미터로 서버에서 분할을 다시 계산**한 뒤, 각 조각마다 구획을 하나씩 만듭니다. 조각 하나라도 실패하면 절대 전체 성공으로 보고하지 않습니다: `{ok, created, errors: [{index, message}], message}`. |

(장치 마커 버전의 분할기는 `POST /api/geo/device/split-apply`이며 [장치 위치·목록·상세](#device-location-lists-detail) 절에 있습니다 — 조각이 무엇이 되든 기하 계산은 같으므로 이 `split-preview`를 그대로 재사용합니다.)

---

## 수동 일정 { #manual-schedule }

장치를 직접 작동시키지 않는 가벼운 일정 항목입니다(특정 날짜에 작업자가 할 일을 적어두는 메모) — 장치를 자동으로 작동시키는 스케줄러와는 별개입니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/schedule/<target_id>` | 도형/구획/시설의 다가오는 일정(하위 항목 포함). |
| POST | `/api/geo/schedule` | 본문: `{target_id, date, time, content, worker}`. `edit_controllers` 필요 — 스케줄러 화면이 요구하는 편집자 권한과 같습니다. 그 아래 역할은 목록을 보기만 하고 만들지는 못합니다. |

---

## 출력 제어 (지도 팝업) { #output-control-map-popups }

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/output/<output_uuid>/state` | 데몬을 통해 출력을 켜고 끕니다. 본문: `{state, channel, duration}`. `edit_controllers` + 장치 스코프 필요. |
| POST | `/api/geo/output_states` | 지도 위젯과 구역 팝업용 배치 raw on/off 상태 조회. 본문: `{ids: [...]}`. 읽기 전용 — 로그인만 필요, 추가 권한 없음. 이전 ETag를 `If-None-Match`로 보내면 상태가 그대로일 때 본문 없는 `304`를 돌려줍니다. 한 번도 응답한 적 없는 장치는 채널마다 상태가 `null`로 오고, 지도는 이를 '알 수 없음'으로 그립니다. |
| POST | `/api/geo/output_runtimes` | 더 무거운 배치 조회(경과시간, 마지막 작동시간, 다음 예약) — 폴링용이 아니라 모달을 열 때만 씁니다. 본문: `{items: [{id, channel}, ...]}` (최대 60개). |
| GET | `/api/geo/output/<output_uuid>/history?hours=` | 듀티사이클/on-off 이력 시계열. `hours` 1~168, 기본 24. |
| POST | `/api/geo/function/<kind>/<func_uuid>/activate` | `kind`는 `custom`\|`conditional`\|`pid`\|`trigger`\|`function`. 본문: `{active: bool}`. `edit_controllers` 필요. |

---

## 필지 가져오기 { #parcel-import }

실제 필지/공원 경계를 지도 도형으로 가져옵니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/parcel/from_address` | 본문: `{address}`. VWorld를 통해 필지(지적) 폴리곤을 조회합니다(API 키는 등록된 `gis_vworld` 레이어에서 해석). |
| POST | `/api/geo/parcel/from_csv` | 멀티파트 `file` — 첫 컬럼이 주소인 CSV를 일괄 가져옵니다. |
| POST | `/api/geo/parcel/save_as_site` | 본문: `{feature, name, map_uuid}`(`map_uuid` 필수). `edit_settings` + 대상 지도 스코프 필요. 가져온 필지를 `site` 도형으로 저장합니다. 같은 필지를 기하 키 기준으로 중복 가져오기하면 `409`로 거부하고, 라벨 도형도 함께 자동 생성합니다. |
| GET | `/api/geo/import/gg_parks/preview?sigun_nm=&limit=` | 경기도 공공공원 경계 가져오기 미리보기(실제 저장 없음). |
| POST | `/api/geo/import/gg_parks` | 본문: `{map_uuid, sigun_nm, limit, delay_sec}`. `edit_settings` + 대상 지도 스코프 필요. 미리 본 공원을 `site` 도형으로 저장합니다. |

---

## 항공/드론 이미지 오버레이 { #aerial-drone-image-overlays }

지도 위에 씌우는 지리참조 래스터 이미지(드론 사진, 항공 이미지)입니다. 업로드·저장은 `edit_controllers`가 필요하고, 진행 상태 조회는 로그인만 하면 됩니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/geo/overlay_image/upload` | 멀티파트 `file` + `layer_id`. `.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff`, `.webp`를 60MB까지 받습니다. 그 레이어에 이전 배치가 없으면 EXIF/XMP 메타데이터로 자동 지리참조하고, 있으면 기존 네 귀퉁이에 텍스처만 교체하며 그대로 유지한 귀퉁이를 함께 알려줍니다. 큰 이미지는 타일 피라미드로 만들고 그 사이 바로 보여줄 축소 미리보기를 함께 만들며, 작은 이미지는 단일 이미지로 그대로 씁니다. |
| POST | `/api/geo/overlay_image/save` | 본문: `{layer_id, coordinates: [[lng,lat], ...] (네 귀퉁이), opacity}`. 귀퉁이 좌표가 바뀌면 타일링을 다시 트리거합니다 — 업로드 시점에 배치가 없던 큰 이미지는 여기서 비로소 타일링이 시작됩니다. |
| GET | `/api/geo/overlay_image/tile_status/<layer_id>` | 타일링 진행 상태 폴링: `{tile_status, render_mode, tile_eligible, tile_url, minzoom, maxzoom, tile_count, tile_error}`. |

---

## 3D 현장 모형 { #site-3d-models }

현장을 담은 3D 모형(바이너리 glTF, `.glb`)을 지도 위에 별도 층으로 그립니다. 모형은 AoT 밖에서 만듭니다(예: 현장 둘레에서 찍은 사진으로). 이 층은 모형을 놓을 자리만 정합니다. 모형 축은 +X 동쪽, +Y 위, +Z 남쪽이고 단위는 미터이며, 모형 원점이 저장된 위도·경도에 놓입니다. 두 경로 모두 `edit_controllers` 권한이 필요합니다.

| Method | Path | Description |
|---|---|---|
| POST | `/api/geo/model3d/upload` | 멀티파트 `file` + `layer_id`, 선택으로 `origin_lat`, `origin_lon`, `heading`, `altitude`, `scale`. `.glb` 만 받고 최대 60 MB 입니다. 요청에 위치가 없으면 층에 저장돼 있던 위치를 그대로 두므로, 파일만 바꿔도 모형이 움직이지 않습니다. 이전 파일은 지웁니다. `{model_url, origin_lat, origin_lon, heading, altitude, scale, placed}` 를 돌려줍니다. |
| POST | `/api/geo/model3d/save` | 본문: `{layer_id, origin_lat, origin_lon, heading, altitude, scale, hide_under_facility}`. `heading` 은 모형을 위에서 볼 때 반시계 방향으로 돌리는 각도(도), `altitude` 는 높이 보정(미터), `scale` 은 모형이 이미 미터 단위이면 1 입니다. 범위를 벗어난 값은 거부합니다. |

### 사진으로 모형 만들기 { #site-3d-model-build }

서버가 모형을 직접 만들 수도 있습니다(이 서버 또는 다른 AoT 서버). 엔진(COLMAP 3.10 과 OpenMVS 2.4.0 도구, `PATH` 또는 `OPENMVS_BIN` 에서 찾음)은 선택 설치이며, 없으면 `capability` 가 `engine_missing` 을 답합니다. Debian 13 arm64 에서는 `edit_settings` 권한이 있는 사용자가 층 설정에서 설치할 수 있습니다(아래 `engine`). COLMAP 은 apt 에서, OpenMVS(AGPL-3.0)는 AoT 릴리스에서 받아 AoT 에 적힌 SHA-256 과 맞는지 확인합니다. Docker 는 컨테이너를 다시 만들면 스스로 다시 설치합니다. 모든 경로는 `edit_controllers` 권한이 필요하고 층의 `layer_id` 를 받으며 `{"ok": true, ...}` 또는 `{"ok": false, "error": "<코드>"}` 로 답합니다. 경로 앞부분은 `/api/geo/model3d/build/` 입니다.

| Method | Path | Description |
|---|---|---|
| GET | `capability` | `local {available, reason, preview_only}`, `limits {max_files, max_pano, max_file_mb}`, `remote {configured, url, can_edit}`. |
| POST | `source` | 멀티파트 `layer_id`, `kind`(`walk`, `pano`, `drone`), `file`(JPEG/PNG 하나 이상. `pano` 는 2:1). 종류별 개수·크기(`sources`)를 답합니다. 모든 파일을 검사한 뒤에야 저장합니다. 상한: 사진 한 장 40 MB·6천만 화소, 요청 한 번 250 MB(`request_too_large`), 보관 총량 20 GB(`storage_full`). |
| GET | `sources` | 저장된 `sources`. 지우기 전까지 남습니다. |
| GET | `thumb` | `layer_id`, `file`: 저장된 사진 한 장의 작은 JPEG(긴 변 320 px). |
| POST | `source/clear` | `{layer_id, kind}`. |
| POST | `server` | `{layer_id, url, api_key, verify_tls?}`: 이 설치본이 쓸 생성 서버. `edit_settings` 권한도 필요합니다. `url` 이 비면 지웁니다. 키는 돌려주지 않으며, `api_key` 를 비우면 방식(또는 http→https)·호스트·포트가 같고 `verify_tls` 를 끄지 않을 때만 저장된 키를 유지합니다. 링크 로컬·메타데이터·멀티캐스트 주소는 거부합니다. |
| POST | `engine` | `{layer_id, action: install\|remove}`. `edit_settings` 권한도 필요합니다. 뒤에서 실행되며 `capability` 와 `status` 가 `engine {state, stage, error, supported, managed, source_url, can_install}` 을 함께 답합니다. `state` 는 `none`, `installing`, `reinstalling`, `installed`, `failed` 중 하나입니다. 만들기가 진행 중이면 거절합니다(`busy`). `remove` 는 AoT 가 설치한 파일만 지우고 시스템 패키지는 남깁니다. |
| POST | `start` | `{layer_id, quality: preview\|standard, server: local\|remote}`. 서버마다 한 번에 하나(`busy`). |
| GET | `status` | `job {state, stage, pct, elapsed_s, server, quality, result, placed, warnings, model_url, placement, cameras}`. |
| POST | `cancel` | `{layer_id}`. |
| POST | `align` | `{layer_id, points: [{file, lat, lon}, {file, lat, lon}]}` — 사진 두 장을 지도에 짚어 `placement` 를 계산합니다. 저장하지는 않습니다. |
| GET | `result` | 서버끼리 쓰는 경로: `ext-…` 층 ID 로 요청한 생성의 GLB. |

생성이 끝나면 업로드와 같은 방식으로 층의 모형 파일을 바꿉니다. 위치는 사진 GPS 로 믿을 만한 맞춤이 나왔을 때만 적용합니다. 원격 서버에는 읽기 전용이 아니고 `edit_controllers` 권한이 있는 사용자의 API 키가 필요합니다. `ext-…` ID 는 API 키로만 받고, 동시에 4개까지(`too_many_builds`)이며, 남은 것은 2일 뒤 지웁니다. 만들었거나 받아 온 모형이 60 MB 를 넘으면 실패(`model_too_large`)하고, 원격 생성은 12시간이 지나면 중단합니다.

---

## 프록시 서비스 { #proxy-services }

브라우저 클라이언트가 상위 서비스의 API 키를 절대 보지 못하게 하고 CORS 제약도 피하도록 서버가 이 외부 서비스들을 중계합니다. 전부 `GET`이며, 대부분 상위 응답을 잠시 캐시합니다(아는 범위에서 표기).

| 엔드포인트 | 대상 |
|---|---|
| `/api/geo/layer_secrets?ids=` | 등록된 레이어 최대 12개의 평문 API 키/URL(페이지에 렌더되는 목록은 마스킹되며, 활성화된 레이어만 여기서 드러납니다). |
| `/api/geo/proxy/rainviewer/meta` | RainViewer 레이더 메타데이터(5분 캐시). |
| `/api/geo/proxy/rainviewer/timestamps` | RainViewer 사용 가능한 프레임 타임스탬프. |
| `/api/geo/proxy/isric?lon=&lat=&property=&depth=&value=` | ISRIC SoilGrids 토양 데이터(5분 캐시). |
| `/api/geo/proxy/openweather?lat=&lon=&units=&input_id=` | OpenWeather 오버레이(키는 서버가 해석 — `input_id`로 지정된 레이어, 없으면 전역 지도 키를 쓰며, 클라이언트가 보낸 키는 무시됨). |
| `/api/geo/proxy/kma?lat=&lon=&input_id=` | 기상청 API 허브 지상 관측 데이터. |
| `/api/geo/proxy/openmeteo` | Open-Meteo 예보(상위 서비스가 다운됐을 때 쿼리별로 60초 재시도 대기). |
| `/api/geo/proxy/wms/<layer_id>?BBOX=&WIDTH=&HEIGHT=` | WMS `GetMap` 타일 프록시. 2단 캐시(디스크 + 브라우저 ETag), 상위 실패 시 오류 대신 투명 1×1 PNG 반환. |
| `/api/geo/tile/<layer_id>/<z>/<x>/<y>` | 키가 필요한 범용 XYZ 타일 프록시(예: OpenWeather 타일 오버레이). |
| `/api/geo/proxy/sentinelhub/<layer_id>?z=&x=&y=` | Sentinel Hub Process API 타일(OAuth2 자격증명은 서버 밖으로 나가지 않음). |
| `/api/geo/proxy/sentinelhub/<layer_id>/value?lat=&lon=` | 범례 표시용, 한 지점의 지수값(NDVI 등). 15분 캐시. |
| `/api/geo/proxy/agromonitoring/<layer_id>?lat=&lon=` | 등록된 폴리곤의 토양수분/온도/NDVI. 30분 캐시. |
| `/api/geo/tile_proxy?url=` | 범용 타일 프록시. `gibs.earthdata.nasa.gov`, `map.pstatic.net`(네이버), `daumcdn.net`(카카오)만 허용목록에 있습니다. |

---

## 설정 { #settings }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/settings` | 전역 GIS 설정: `saved_state`, `geo_layers`(활성화된 레이어만), `search_inputs`, `search_provider`, `terrain_available`. 설정 편집 권한이 필요합니다 — `saved_state`에 지도 제공자 API 키가 평문으로 실리므로, 권한이 없으면 권한 오류가 납니다. 길 찾기 서비스의 키는 싣지 않고, 고른 서비스(`route_provider`)와 서비스 목록(`route_providers`)만 싣습니다. |
| POST | `/api/geo/settings` | 전역 설정 갱신 — 검색 제공자, 지도 라이브러리를 로컬에서 서빙할지 CDN에서 받을지, 기본 중심 좌표와 줌, 줌/컬링 임계값, 렌더링 스위치, `theme_*` 키(색상 + 라벨·표시 토글, 패널 배경), 길 찾기 서비스(`route_provider`, `route_api_key`, `route_api_key_clear`). 키에 쓰이지 않는 글자가 든 `route_api_key` 는 아무것도 저장하기 전에 거절됩니다. 설정 편집 권한이 필요합니다. 쓰기는 (한 번에 하나씩) 직렬화돼 갱신 유실 경쟁을 막습니다. 3D 지형은 더 이상 이 전역 설정에 속하지 않습니다 — 지도 자체의 컨트롤에서 지도별로 켜고 끄며, 그 상태는 브라우저에 저장됩니다. |
| GET | `/api/geo/settings/length_unit` | `{length_unit, supported: ["mm","cm","m","in","ft"]}`. |
| PUT | `/api/geo/settings/length_unit` | 본문: `{length_unit}`. `edit_settings` 필요. 캐시된 클라이언트 측 지도 설정을 TTL을 기다리지 않고 즉시 무효화합니다. |

---

## 물 회로 { #water-network }

`GET /api/geo/water_net?map_uuid=<uuid>` 는 지도의 배관을 읽을 때마다 기하로 풀어 회로를 세우고 아무것도 저장하지 않습니다. `edit_settings` 권한과 그 지도의 그룹 스코프가 필요합니다(없으면 `403`, `map_uuid` 가 없으면 `400`, 없는 지도는 `404`).

| 칸 | 뜻 |
|---|---|
| `summary` | 배관 수, 다른 배관과 이어진 지관, 배관에 붙은 노즐, 부품, 회로 수 |
| `networks` | 회로마다 배관·노즐·공급 부품·고리, 그리고 펌프 정격 대 수요(`pump_lpm`, `demand_lpm`, `pump_ratio`)와 가득 찬 탱크가 버티는 시간(`tank_l`, `tank_min`). 모르는 값은 `null` 이고 `pump_note` / `tank_note` 가 이유를 말합니다(`no-pump`, `no-rating`, `no-tank`, `no-capacity`, `no-demand`) |
| `areas` | 대지·구역마다 안에 든 노즐의 회로와 공통 상류 경로 |
| `parts` | 부품마다 연결된 장치(`device`, `device_kind`), 5 m 안에 마커가 여럿이면 후보(`candidates`, 이때는 어느 것도 연결하지 않음), 상류 경로, 하류 노즐 수 |
| `checks` | 점검 항목: `network-disconnected`, `no-source`, `area-pipe-mismatch`, `emitter-no-flow`, `part-unattached`, `part-device-ambiguous`, `network-loop` |

공급 부품이 없는 회로에는 상류 경로가 없습니다. 응답은 항목을 알리기만 하고 데이터를 바꾸지 않습니다. 노즐이 어느 출력의 몫인지는 지금처럼 담당 구역이 정합니다.

`GET /api/geo/water_net/paths?map_uuid=<uuid>` (오버레이처럼 로그인만 필요)는 출력마다 그 물이 지나는 배관·부품 id 를 `outputs` 로 돌려줍니다(공급이 있는 회로만). 지도 위젯이 한 번 읽어 두고, 켜진 출력의 경로를 같은 설비 색으로 굵게 그립니다.

### 지형 모델 바꾸기

같은 데이터로 지도의 지형(DEM)도 바꿀 수 있습니다: 실제로 바꾸기 전에 다른 지형 모델로 계산하면 각 회로의 압력·유량이 어떻게 달라지는지 미리 보고, 바꾸거나 되돌릴 수 있습니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/water_net/terrain_switch?map_uuid=<uuid>` | 지금 계산에 쓰이는 DEM(`current`), 바꿀 수 있는 다른 DEM 입력들(`candidates`, 각각 `{id, name}`), 아직 유효한 마지막 바꾸기 기록(`switched: {from, to, at}`, 없으면 `null`)을 돌려줍니다. 키는 싣지 않습니다. `edit_settings`와 그 지도의 그룹 스코프가 필요합니다. |
| POST | `/api/geo/water_net/terrain_switch/preview` | 본문: `{map_uuid, candidate_id, restart?}`. `candidate_id`로 바꿨을 때를 미리보기로 시작하거나 그 상태를 확인합니다 — 아무것도 저장하거나 바꾸지 않습니다. 같은 요청을 되풀이해 상태를 봅니다: 계산 중이면 `state`가 `warming`, 끝나면 `ready`(각 회로의 압력 단계·압력 범위·최소 유량 비율을 이전·이후로 담은 `result`와 가장 많이 바뀐 배관 구간), 실패면 `failed`, 지도에 배관이 없으면 `empty`. 이 후보의 지난 미리보기 이후 결과를 바꿀 수 있는 입력(예: 배관 지름)을 고쳤을 때만 `restart: true`를 보냅니다 — 아니면 되풀이 요청은 아직 유효한 결과를 그대로 돌려줍니다. `edit_settings`와 그 지도의 그룹 스코프가 필요하며, `candidate_id`가 없으면 `400`. |
| POST | `/api/geo/water_net/terrain_switch/activate` | 본문: `{map_uuid, candidate_id}`. `candidate_id`를 활성 DEM으로 켜고 다른 DEM 입력은 모두 끄며, 되돌릴 수 있도록 이전에 켜져 있던 것을 기억해 둡니다. `edit_controllers`와 그 지도의 그룹 스코프가 필요하며, `candidate_id`가 없으면 `400`, 후보가 없거나 이미 활성 상태면 `409`. |
| POST | `/api/geo/water_net/terrain_switch/revert` | 본문: `{map_uuid}`. 마지막 활성화를 되돌려, 그 전에 켜져 있던 DEM 입력들을 다시 켭니다. `edit_controllers`와 그 지도의 그룹 스코프가 필요하며, 되돌릴 것이 없으면 `409`. |

네 가지 모두 `map_uuid`가 필요합니다(없으면 `400`).

## 지도 정렬 { #map-ordering }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/map/<map_uuid>/site_order` | 저장된 부지 목록 표시 순서와 부지별 구역 순서. 로그인만 필요. |
| POST | `/api/geo/map/<map_uuid>/site_order` | 본문: `{order}` 그리고/또는 `{site_key, zone_order}`. `edit_settings` + 지도 스코프 필요. |

---

## 시각·일출일몰 { #time-solar }

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/geo/local_time?lat=&lng=&at=` | 지도 위젯 시계 독용 — 현지 타임존/시각(항상 지금 이 순간)과 일출·일몰 이벤트 창(어제부터 모레까지). 기준은 보통 오늘이지만, 지도의 시간 슬라이더가 다른 때로 가 있으면 `at`(epoch 밀리초, 지금으로부터 30일 안) 기준으로 바뀐다. |
| GET | `/api/geo/sun_event?target_id=` | 대상이 물려받은 위치 기준 오늘의 일출·일몰(하루 중 초 단위). |
| GET | `/api/geo/weather_state?site=&lat=&lng=&t=` | 지도 위젯 기상 표현용 상태 한 벌 — 강수·풍속·풍향·운량·시정·기온, 그 현재값이 위젯의 문턱(바람·강수·서리·폭염)을 넘었을 때의 위험, 태양 고도·방위·단계. 값은 사용자가 마련한 출처에서만 온다 — 지도에 등록된 GIS 입력 중 기상 값을 주는 것(**기상 데이터 출처로 사용**을 켠 것)과 대지에 기상대로 지정한 장치. 두 갈래 중 어느 쪽을 먼저 볼지는 위젯 옵션이 정하고, 항목마다 허용 지연을 넘지 않은 값이 처음 있는 출처를 쓴다. `site`(대지 id) 와/또는 `lat`+`lng`, 그리고 선택적으로 `t`(지도의 시간 슬라이더가 가 있는 시각 — ISO 8601 또는 epoch 초·밀리초)를 받는다 — 지금과 5분 넘게 다르면 지금 상태(이때는 `timeline` 도 함께 실린다) 대신 그 시각의 상태(미래는 GIS 입력 예보, 과거는 기상대·GIS 입력 이력)로 응답이 바뀐다. 그 밖에 위젯 옵션(`order`·`max_age`·`hz_wind`·`hz_precip`·`hz_temp`·`hz_heat`·`tint_lo`·`tint_hi`)도 받는다. 출처가 하나도 없으면 값이 비어서 오고, GIS 입력 결과는 5분 캐시하며(장치 값은 매번 읽는다) 출처가 실패해도 태양 위치와 있는 값으로 응답한다. |

---

## 구획/구역 일지 (`/geo/journal`) { #plotzone-journal-geojournal }

**다른 접두사입니다** — `/api/geo`가 아니라 `/geo/journal` 밑에 있습니다. 일지는 구획·구역·부지에 대해 지정한 기간의 GDD, DLI, 일장, 관수량, 기상을 담은 생성 보고서로, 백그라운드에서 한 번 만들어진 뒤 저장된 스냅샷에서 그대로 서빙됩니다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/geo/journal/plot_history?area_id=` | 주어진 지도 영역을 거쳐간 구획/작물 목록 — 일지 대상 선택기에서 씁니다. |
| GET | `/geo/journal` | 일지 허브 페이지(최근 일지 + 생성 폼). 이 페이지를 열면 재시작 등으로 중단된 생성도 함께 회수합니다 — 그러지 않으면 그 일지가 영영 "생성 중"으로 남습니다. |
| POST | `/geo/journal` | 본문: `{target_type: 'plot'\|'zone'\|'site', target_id, start, end, measurements?, granularity?}`. 요청한 기간/채널 수가 너무 비싸면 작업을 시작하기도 전에 거부합니다. 비동기 백그라운드 생성을 시작합니다. JSON 호출자는 `{ok, unique_id, url}`을, 그 외는 리다이렉트를 받습니다. `edit_plots` 필요. |
| GET | `/geo/journal/<journal_uuid>?format=html\|md\|json\|csv\|odt&granularity=` | **저장된** 스냅샷을 읽습니다 — 원본 데이터를 다시 계산하지 않습니다(곡선 델타처럼 표시 전용 값 일부는 조회 시점에 계산). `granularity`는 `day`\|`week`\|`month`\|`stage`\|`all`이며 저장된 단위보다 굵게만 볼 수 있습니다. 단계가 있는 일지는 단계별로 열리고, 없으면 저장 단위 그대로 열립니다. 생성이 끝나기 전에 파일 형식을 요청하면 `409`. `csv`는 엑셀 호환용 UTF-8 BOM 포함, `odt`는 `application/vnd.oasis.opendocument.text`. |
| DELETE | `/geo/journal/<journal_uuid>` | 일지와 거기 달린 노트를 삭제합니다. `edit_plots` 필요. |
| GET | `/geo/journal/target_info?target_type=&target_id=` | 대상의 가장 이른 데이터 날짜, 그 대상 시간대 기준의 오늘 날짜, 사용 가능한 측정 그룹 — 생성 폼을 미리 채우는 용도입니다. 최선노력이며 실패해도 조용히 넘어갑니다. |

---

## 그 밖 { #other }

- `POST /api/tools/kma_lookup` — 작은 독립 유틸리티입니다(다른 접두사, `/api/geo/`가 아니라 `/api/tools/`): 주어진 위경도에 대한 기상청 격자 좌표(nx, ny)의 최근접 조회.

---

## 응답 코드

| 코드 | 의미 |
|------|------|
| 200 | 성공 |
| 201 | 생성 성공 |
| 400 | 잘못된 요청 (검증 오류) |
| 401 | 인증 필요 |
| 403 | 권한 없음 (권한, 스코프, 또는 읽기 전용 API 키) |
| 404 | 리소스 없음 |
| 409 | 충돌 (예: 이미 점유된 바인딩 슬롯, 참조 때문에 막힌 삭제, 필지 중복 가져오기) |
| 500 | 서버 오류 |
