# Skylight device API (`hq/`) — captured reference

Base `https://app.ourskylight.com/hq/` · staging `https://staging.ourskylight.com/hq/`
Auth **HTTP Basic** — password is the 36-char `token` from `POST frames/bind`.
Format **JSON:API** (`data`/`included`/`meta`); conditional GETs return **304**.
Recurrence is **RFC 5545** (`rrule`) for both events and meal sittings.

`included` types observed: `list_item`, `category`, `meal_category`, `meal_recipe`, `event_notification_setting`, `avatar`.

144 live flows · 27 endpoints · both tiers (`basic` + `cal_plus`), household fully populated.

## `GET /hq/categories`
status [200] · 5x

**Response**
```json
{
 "data": [
  {
   "id": "10000003",
   "type": "category_detail",
   "attributes": {
    "id": 10000003,
    "color": "#cb434c",
    "label": "Casey",
    "selected_for_chore_chart": true,
    "linked_to_profile": true,
    "profile_picture_urls": {
     "original": "https://skylight-frame-res.cloudinary.com/image/upload/v1759948691/avatars/avatar_raccoon.png",
     "xl": "https://skylight-frame-res.cloudinary.com/image/upload/w_336,h_336,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
     "large": "https://skylight-frame-res.cloudinary.com/image/upload/w_112,h_112,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
     "medium": "https://skylight-frame-res.cloudinary.com/image/upload/w_80,h_80,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
     "small": "https://skylight-frame-res.cloudinary.com/image/upload/w_48,h_48,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png"
    }
   },
   "relationships": {
    "family_member": {
     "data": {
      "id": "2621740",
      "type": "family_member"
     }
    },
    "source_calendars": {
     "data": []
    },
    "source_calendar_categorizations": {
     "data": []
    },
    "avatar": {
     "data": {
      "id": "37",
      "type": "avatar"
     }
    },
    "hat": {
     "data": null
    }
   }
  }
 ],
 "included": [
  {
   "id": "37",
   "type": "avatar",
   "attributes": {
    "name": "raccoon",
    "image_url": "https://skylight-frame-res.cloudinary.com/image/upload/v1759948691/avatars/avatar_raccoon.png",
    "kind": "default",
    "display_position": null,
    "reward_anima
```

## `GET /hq/calendar_events`
status [200] · 5x · query `after`, `before`, `include`

**Response**
```json
{
 "data": [
  {
   "id": "11309245702-1785729600",
   "type": "calendar_event",
   "attributes": {
    "uid": "from-app-0123456789abcdef0123456789abcdef",
    "summary": "Weekly Event 1",
    "invited_emails": [],
    "status": "approved",
    "all_day": false,
    "timezone": "America/New_York",
    "starts_at": "2026-08-03T04:00:00.000Z",
    "ends_at": "2026-08-03T05:00:00.000Z",
    "recurring": true,
    "recurring_config": true,
    "rrule": [
     "RRULE:FREQ=WEEKLY;INTERVAL=1;UNTIL=20261121T235959Z;WKST=SU;BYDAY=MO"
    ],
    "master_event_id": null,
    "description": "",
    "location": "",
    "lat": null,
    "lng": null,
    "source": "skylight",
    "kind": "standard",
    "editable": true,
    "countdown_enabled": false,
    "owner_email": "<email>",
    "calendar_id": null,
    "supports_notification_settings": true
   },
   "relationships": {
    "categories": {
     "data": [
      {
       "id": "10000003",
       "type": "category"
      }
     ]
    },
    "event_notification_setting": {
     "data": {
      "id": "10000001",
      "type": "event_notification_setting"
     }
    },
    "calendar_account": {
     "data": null
    }
   }
  },
  {
   "id": "11309245702-1786334400",
   "type": "calendar_event",
   "attributes": {
    "uid": "from-app-0123456789abcdef0123456789abcdef",
    "summary": "Weekly Event 1",
    "invited_emails": [],
    "status": "approved",
    "all_day": false,
    "timezone": "America/New_York",
    "starts_at": "2026-08-10T04:00:00.000Z",
    "ends_at": "2026-08-10T05:00:00.000Z",
    "recurring": true,
    "recurring_config
```

## `GET /hq/calendar_events/countdowns`
status [200] · 5x · query `include`, `timezone`

**Response**
```json
{
 "data": [],
 "included": []
}
```

## `GET /hq/messages`
status [200] · 4x · query `sync_token`

**Response**
```json
{
 "data": [
  {
   "id": "1822926475",
   "type": "message_state",
   "attributes": {
    "asset_url": "https://d31bkqsbdz9wty.cloudfront.net/dkM10TaUX_Q9JZFsuPh7QA-0.jpg?<signed-query-removed>",
    "album_ids": [],
    "caption": "",
    "created_at": "2026-08-07T03:56:41.387Z",
    "from_email": "<email>",
    "asset_type": "photo"
   },
   "meta": {
    "sync_token": "<redacted>"
   }
  },
  {
   "id": "1822926617",
   "type": "message_state",
   "attributes": {
    "asset_url": "https://d31bkqsbdz9wty.cloudfront.net/sbopRC6ZYOUozNbnx_r3ZA-0.jpg?<signed-query-removed>",
    "album_ids": [],
    "caption": "",
    "created_at": "2026-08-07T03:57:07.709Z",
    "from_email": "<email>",
    "asset_type": "photo"
   },
   "meta": {
    "sync_token": "<redacted>"
   }
  }
 ],
 "meta": {
  "has_next": false,
  "next_sync_token": "<red
```

## `GET /hq/frames/{frame}/albums`
status [200] · 5x

**Response**
```json
{
 "data": []
}
```

## `GET /hq/frames/{frame}/event_notification_settings`
status [200] · 4x

**Response**
```json
{
 "data": {
  "id": "10000001",
  "type": "event_notification_setting",
  "attributes": {
   "early": true,
   "on_time": true,
   "early_minutes_before": 10,
   "sound_on": false
  }
 }
}
```

## `PUT /hq/frames/{frame}/event_notification_settings`
status [200] · 2x

**Request**
```json
{
 "early": true,
 "early_minutes_before": 10,
 "on_time": true,
 "sound_on": false
}
```

**Response**
```json
{
 "data": {
  "id": "1000002",
  "type": "frame",
  "attributes": {
   "name": "skylight-mini-0000",
   "apps": [
    "calendar"
   ],
   "timezone": "America/New_York",
   "category_id": null,
   "brightness": 255,
   "slideshow_speed": 10,
   "slideshow_style": 0,
   "sleeps_at": "21:00",
   "wakes_at": "06:00",
   "currently_sleeping": false,
   "sleep_mode_on": false,
   "start_sound": false,
   "show_caption": true,
   "show_heart": true,
   "blur_effect": true,
   "current_album_id": -1,
   "side_by_side": false,
   "sleep_mode": "screen_off",
   "sleep_sound": null,
   "sleep_sound_volume": 70,
   "nightlight": false,
   "nightlight_brightness": 65,
   "nightlight_color": "off",
   "notification_email": "<email>",
   "plus": true,
   "trialing": false,
   "trial_expires_at": null,
   "user_created_at": "2026-08-07T01:43:17.905Z",
   "feature_bundle": {
    "chores": {
     "enabled": true
    },
    "dinner_plans": {
     "enabled": false
    },
    "lists": {
     "enabled": true
    },
    "countdowns": {
     "enabled": true
    },
    "albums": {
     "enabled": true
    },
    "character_customization": {
     "enabled": true
    },
    "character_accessories": {
     "enabled": true
    },
    "captions": {
     "enabled": true
    },
    "doodles": {
     "enabled": true
    },
    "greeting_cards": {
     "enabled": true
    },
    "magic_import": {
     "enabled": true
    },
    "meal_planning": {
     "enabled": true,
     "unsupported_hardware": false
    },
    "nudges": {
     "enabled": true
    },
    "photos": {
     "enabled": true
    },
    "remo
```

## `POST /hq/status_reports`
status [200] · 5x

**Request**
```json
"application_version_code=22909&os_build_version=12342917&manufacturer=Google&serial_number=&apk_signing_key_md5=7da72e8fe477fad0d116c4c29cf08181"
```

**Response**
```json
{
 "data": {
  "id": "450195283",
  "type": "status_report",
  "attributes": {
   "application_version_code": 22909,
   "watchdog_version_code": 1,
   "skyboard_version_code": null,
   "os_build_version": "12342917",
   "serial_number": "",
   "network_connection_quality": "1209kpbs",
   "disk_usage": "0",
   "manufacturer": "Google",
   "memory_usage": null,
   "os_api_level": null,
   "abi": null,
   "disk_used_mb": null,
   "disk_total_mb": null,
   "ram_used_mb": null,
   "ram_total_mb": null,
   "device_uptime_seconds": null,
   "app_timezone": null,
   "emmc_pre_eol_info": null,
   "emmc_lifetime_type_a": null,
   "emmc_lifetime_type_b": null,
   "emmc_lifetime_exceeded": null
  }
 },
 "meta": {
  "poll_interval_minutes": 5,
  "next_application_version": null,
  "next_watchdog_version": null,
  "next_skyboard_version": {
   "apk_url": "https://skylight-apks-production.<account>.r2.cloudflarestorage.com/23045/skylight.keyboard-release-1.1_23045.apk?<signed-query-removed>",
   "md5_hash": "46fc79ff6605c08377ef07539869df58"
  }
 }
}
```

## `GET /hq/frames/timezone`
status [200] · 1x

**Response**
```json
{
 "data": {
  "id": "America/New_York",
  "current_time": "2026-08-06T23:49:25-04:00",
  "gmt_offset": -18000,
  "code": "<INTENTIONALLY_BLANK>",
  "lat": "39.78017",
  "lng": "-89.64970",
  "country_code": "US",
  "city": "Springfield",
  "state_prov": "Illinois",
  "country_name": "United States"
 }
}
```

## `POST /hq/frames/bind`
status [200] · 1x

**Request**
```json
"code=000000&role=calendar_or_photo_frame"
```

**Response**
```json
{
 "data": {
  "id": "1000002",
  "type": "authenticated_frame",
  "attributes": {
   "name": "skylight-mini-0000",
   "apps": [
    "calendar"
   ],
   "timezone": null,
   "category_id": null,
   "brightness": 255,
   "slideshow_speed": 10,
   "slideshow_style": 0,
   "sleeps_at": null,
   "wakes_at": null,
   "currently_sleeping": false,
   "sleep_mode_on": false,
   "start_sound": false,
   "show_caption": true,
   "show_heart": true,
   "blur_effect": true,
   "current_album_id": null,
   "side_by_side": false,
   "sleep_mode": "screen_off",
   "sleep_sound": null,
   "sleep_sound_volume": 70,
   "nightlight": false,
   "nightlight_brightness": 65,
   "nightlight_color": "off",
   "notification_email": "<email>",
   "plus": false,
   "trialing": false,
   "trial_expires_at": null,
   "user_created_at": "2026-08-07T01:43:17.905Z",
   "feature_bundle": {
    "chores": {
     "enabled": true
    },
    "dinner_plans": {
     "enabled": true
    },
    "lists": {
     "enabled": true
    },
    "countdowns": {
     "enabled": true
    },
    "captions": {
     "enabled": false
    },
    "videos": {
     "enabled": false
    },
    "photos": {
     "enabled": false
    },
    "bundle_name": "basic",
    "bundle_names": [
     "basic"
    ]
   },
   "bundle_entitlement": {
    "available": true
   },
   "token": "<redacted>",
   "code": "__ACTIVATION_CODE_PLACEHOLDER__"
  },
  "relationships": {
   "device": {
    "data": {
     "id": "1000006",
     "type": "device"
    }
   },
   "user": {
    "data": {
     "id": "10000007",
     "type": "user"
    }
   },
   "event_noti
```

## `POST /hq/frames/release`
status [200] · 1x

**Request**
```json
"code=000000&role=calendar_or_photo_frame"
```

**Response**
```json
{
 "data": {
  "id": "1000002",
  "type": "release_frame",
  "attributes": {
   "name": "skylight-mini-0000",
   "apps": [
    "calendar"
   ],
   "timezone": null,
   "category_id": null,
   "brightness": 255,
   "slideshow_speed": 10,
   "slideshow_style": 0,
   "sleeps_at": null,
   "wakes_at": null,
   "currently_sleeping": false,
   "sleep_mode_on": false,
   "start_sound": false,
   "show_caption": true,
   "show_heart": true,
   "blur_effect": true,
   "current_album_id": null,
   "side_by_side": false,
   "sleep_mode": "screen_off",
   "sleep_sound": null,
   "sleep_sound_volume": 70,
   "nightlight": false,
   "nightlight_brightness": 65,
   "nightlight_color": "off",
   "notification_email": "<email>",
   "plus": false,
   "trialing": false,
   "trial_expires_at": null,
   "user_created_at": "2026-08-07T01:43:17.905Z",
   "feature_bundle": {
    "chores": {
     "enabled": true
    },
    "dinner_plans": {
     "enabled": true
    },
    "lists": {
     "enabled": true
    },
    "countdowns": {
     "enabled": true
    },
    "captions": {
     "enabled": false
    },
    "videos": {
     "enabled": false
    },
    "photos": {
     "enabled": false
    },
    "bundle_name": "basic",
    "bundle_names": [
     "basic"
    ]
   },
   "bundle_entitlement": {
    "available": true
   },
   "token": "<redacted>",
   "code": "__ACTIVATION_CODE_PLACEHOLDER__"
  },
  "relationships": {
   "device": {
    "data": {
     "id": "1000006",
     "type": "device"
    }
   },
   "user": {
    "data": {
     "id": "10000007",
     "type": "user"
    }
   },
   "event_notificati
```

## `PUT /hq/frames/{frame}/notification_config`
status [200] · 3x

**Request**
```json
"notification_token=<redacted>"
```

**Response**
```json
{
 "data": {
  "id": "1000002",
  "type": "frame",
  "attributes": {
   "name": "skylight-mini-0000",
   "apps": [
    "calendar"
   ],
   "timezone": "America/New_York",
   "category_id": null,
   "brightness": 255,
   "slideshow_speed": 10,
   "slideshow_style": 0,
   "sleeps_at": "21:00",
   "wakes_at": "06:00",
   "currently_sleeping": false,
   "sleep_mode_on": false,
   "start_sound": false,
   "show_caption": true,
   "show_heart": true,
   "blur_effect": true,
   "current_album_id": -1,
   "side_by_side": false,
   "sleep_mode": "screen_off",
   "sleep_sound": null,
   "sleep_sound_volume": 70,
   "nightlight": false,
   "nightlight_brightness": 65,
   "nightlight_color": "off",
   "notification_email": "<email>",
   "plus": true,
   "trialing": false,
   "trial_expires_at": null,
   "user_created_at": "2026-08-07T01:43:17.905Z",
   "feature_bundle": {
    "chores": {
     "enabled": true
    },
    "dinner_plans": {
     "enabled": false
    },
    "lists": {
     "enabled": true
    },
    "countdowns": {
     "enabled": true
    },
    "albums": {
     "enabled": true
    },
    "character_customization": {
     "enabled": true
    },
    "character_accessories": {
     "enabled": true
    },
    "captions": {
     "enabled": true
    },
    "doodles": {
     "enabled": true
    },
    "greeting_cards": {
     "enabled": true
    },
    "magic_import": {
     "enabled": true
    },
    "meal_planning": {
     "enabled": true,
     "unsupported_hardware": false
    },
    "nudges": {
     "enabled": true
    },
    "photos": {
     "enabled": true
    },
    "remo
```

## `PUT /hq/frames/{frame}/settings`
status [200] · 2x

**Request**
```json
"slideshow_speed=10&wakes_at=06%3A00&blur_effect=true&timezone=America%2FNew_York&sleep_mode_on=false&side_by_side=false&media_stream_volume=50&brightness=255&current_album_id=-1&slideshow_style=0&currently_sleeping=false&show_heart=true&start_sound=false&sleeps_at=21%3A00"
```

**Response**
```json
{
 "data": {
  "id": "1000002",
  "type": "frame",
  "attributes": {
   "name": "skylight-mini-0000",
   "apps": [
    "calendar"
   ],
   "timezone": "America/New_York",
   "category_id": null,
   "brightness": 255,
   "slideshow_speed": 10,
   "slideshow_style": 0,
   "sleeps_at": "21:00",
   "wakes_at": "06:00",
   "currently_sleeping": false,
   "sleep_mode_on": false,
   "start_sound": false,
   "show_caption": true,
   "show_heart": true,
   "blur_effect": true,
   "current_album_id": -1,
   "side_by_side": false,
   "sleep_mode": "screen_off",
   "sleep_sound": null,
   "sleep_sound_volume": 70,
   "nightlight": false,
   "nightlight_brightness": 65,
   "nightlight_color": "off",
   "notification_email": "<email>",
   "plus": true,
   "trialing": false,
   "trial_expires_at": null,
   "user_created_at": "2026-08-07T01:43:17.905Z",
   "feature_bundle": {
    "chores": {
     "enabled": true
    },
    "dinner_plans": {
     "enabled": false
    },
    "lists": {
     "enabled": true
    },
    "countdowns": {
     "enabled": true
    },
    "albums": {
     "enabled": true
    },
    "character_customization": {
     "enabled": true
    },
    "character_accessories": {
     "enabled": true
    },
    "captions": {
     "enabled": true
    },
    "doodles": {
     "enabled": true
    },
    "greeting_cards": {
     "enabled": true
    },
    "magic_import": {
     "enabled": true
    },
    "meal_planning": {
     "enabled": true,
     "unsupported_hardware": false
    },
    "nudges": {
     "enabled": true
    },
    "photos": {
     "enabled": true
    },
    "remo
```

## `GET /hq/frames/{frame}/household_config`
status [200, 304] · 10x

**Response**
```json
{
 "data": {
  "id": "5276119",
  "type": "household_config",
  "attributes": {
   "disney_profile_pictures": true,
   "disney_screensaver": false
  }
 }
}
```

## `GET /hq/frames/{frame}/lists`
status [200, 304] · 7x

**Response**
```json
{
 "data": [
  {
   "id": "1000004",
   "type": "list",
   "attributes": {
    "label": "Grocery List",
    "color": "#B6E085",
    "kind": "shopping",
    "hide_on_device": false,
    "draft": false,
    "default_grocery_list": true
   },
   "relationships": {
    "list_items": {
     "data": [
      {
       "id": "100000008",
       "type": "list_item"
      },
      {
       "id": "222853370",
       "type": "list_item"
      }
     ]
    }
   }
  },
  {
   "id": "7239622",
   "type": "list",
   "attributes": {
    "label": "To-Do List",
    "color": "#A8D4D3",
    "kind": "to_do",
    "hide_on_device": false,
    "draft": false,
    "default_grocery_list": false
   },
   "relationships": {
    "list_items": {
     "data": [
      {
       "id": "222851356",
       "type": "list_item"
      },
      {
       "id": "222851339",
       "type": "list_item"
      }
     ]
    }
   }
  }
 ],
 "included": [
  {
   "id": "100000008",
   "type": "list_item",
   "attributes": {
    "id": 100000008,
    "label": "Milk",
    "status": "pending",
    "section": null,
    "position": 1,
    "created_at": "2026-08-07T03:45:57.318Z",
    "draft": false
   },
   "relationships": {
    "list": {
     "data": {
      "id": "1000004",
      "type": "list"
     }
    }
   }
  },
  {
   "id": "222853370",
   "type": "list_item",
   "attributes": {
    "id": 222853370,
    "label": "Cereal",
    "status": "pending",
    "section": "Pantry",
    "position": 3,
    "created_at": "2026-08-07T03:55:56.352Z",
    "draft": false
   },
   "relationships": {
    "list": {
     "data": {
      "id": 
```

## `GET /hq/chores`
status [200, 304] · 24x · query `after`, `before`, `include_late`, `include_up_for_grabs`

**Response**
```json
{
 "data": [
  {
   "id": "10000005",
   "type": "chore",
   "attributes": {
    "id": 10000005,
    "group": "10000005",
    "series": "10000005",
    "summary": "A simple task",
    "description": "Finish a task",
    "status": "pending",
    "start": "2026-08-06",
    "recurring_until": "2026-08-29",
    "recurrence_set": [
     "RRULE:FREQ=DAILY;INTERVAL=1;UNTIL=20260829"
    ],
    "completed_on": null,
    "completed_at": null,
    "reward_points": null,
    "emoji_icon": null,
    "routine": false,
    "position": 1,
    "timer_seconds": null,
    "renewal_unit": null,
    "renewal_interval": null,
    "origin": "user",
    "start_time": "13:00",
    "up_for_grabs": false,
    "recurring": true
   },
   "relationships": {
    "category": {
     "data": {
      "id": "10000003",
      "type": "category"
     }
    },
    "completed_category": {
     "data": null
    },
    "linked_task_group": {
     "data": null
    },
    "habit_tracker": {
     "data": null
    }
   }
  },
  {
   "id": "10000005-2026-08-07",
   "type": "chore",
   "attributes": {
    "id": "10000005-2026-08-07",
    "group": "10000005",
    "series": "10000005",
    "summary": "A simple task",
    "description": "Finish a task",
    "status": "pending",
    "start": "2026-08-07",
    "recurring_until": "2026-08-29",
    "recurrence_set": [
     "RRULE:FREQ=DAILY;INTERVAL=1;UNTIL=20260829"
    ],
    "completed_on": null,
    "completed_at": null,
    "reward_points": null,
    "emoji_icon": null,
    "routine": false,
    "position": 1,
    "timer_seconds": null,
    "renewal_unit": null,
    "rene
```

## `GET /hq/frames/{frame}/show`
status [200, 304] · 5x

**Response**
```json
{
 "data": {
  "id": "1000002",
  "type": "frame",
  "attributes": {
   "name": "skylight-mini-0000",
   "apps": [
    "calendar"
   ],
   "timezone": "America/New_York",
   "category_id": null,
   "brightness": 255,
   "slideshow_speed": 10,
   "slideshow_style": 0,
   "sleeps_at": "21:00",
   "wakes_at": "06:00",
   "currently_sleeping": false,
   "sleep_mode_on": false,
   "start_sound": false,
   "show_caption": true,
   "show_heart": true,
   "blur_effect": true,
   "current_album_id": -1,
   "side_by_side": false,
   "sleep_mode": "screen_off",
   "sleep_sound": null,
   "sleep_sound_volume": 70,
   "nightlight": false,
   "nightlight_brightness": 65,
   "nightlight_color": "off",
   "notification_email": "<email>",
   "plus": true,
   "trialing": false,
   "trial_expires_at": null,
   "user_created_at": "2026-08-07T01:43:17.905Z",
   "feature_bundle": {
    "chores": {
     "enabled": true
    },
    "dinner_plans": {
     "enabled": false
    },
    "lists": {
     "enabled": true
    },
    "countdowns": {
     "enabled": true
    },
    "albums": {
     "enabled": true
    },
    "character_customization": {
     "enabled": true
    },
    "character_accessories": {
     "enabled": true
    },
    "captions": {
     "enabled": true
    },
    "doodles": {
     "enabled": true
    },
    "greeting_cards": {
     "enabled": true
    },
    "magic_import": {
     "enabled": true
    },
    "meal_planning": {
     "enabled": true,
     "unsupported_hardware": false
    },
    "nudges": {
     "enabled": true
    },
    "photos": {
     "enabled": true
    },
    "remo
```

## `GET /hq/rewards`
status [200, 304] · 4x · query `redeemed_at_min`

**Response**
```json
{
 "data": [
  {
   "id": "12658391",
   "type": "reward",
   "attributes": {
    "name": "A gold star",
    "emoji_icon": null,
    "description": "You get a gold star for being awesome",
    "point_value": 5,
    "respawn_on_redemption": true,
    "redeemed_at": null,
    "origin": "user"
   },
   "relationships": {
    "category": {
     "data": {
      "id": "10000003",
      "type": "category"
     }
    }
   },
   "meta": {
    "just_redeemed": false,
    "redeemed_by_device_id": null
   }
  }
 ]
}
```

## `GET /hq/reward_points`
status [200, 304] · 10x

**Response**
```json
[
 {
  "category_id": 10000003,
  "lifetime_points_earned": 0,
  "current_point_balance": 0
 }
]
```

## `GET /hq/meals/categories`
status [200, 304] · 9x

**Response**
```json
{
 "data": [
  {
   "id": "1000098",
   "type": "meal_category",
   "attributes": {
    "color": "#A8D4D3",
    "label": "Breakfast",
    "enabled": true,
    "position": 0
   }
  },
  {
   "id": "1000099",
   "type": "meal_category",
   "attributes": {
    "color": "#F66951",
    "label": "Lunch",
    "enabled": true,
    "position": 1
   }
  }
 ]
}
```

## `GET /hq/meals/recipes`
status [200, 304] · 9x

**Response**
```json
{
 "data": [
  {
   "id": "20000178",
   "type": "meal_recipe",
   "attributes": {
    "summary": "Milk & Cereal",
    "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
    "draft": false
   },
   "relationships": {
    "meal_category": {
     "data": {
      "id": "1000098",
      "type": "meal_category"
     }
    }
   }
  },
  {
   "id": "20000179",
   "type": "meal_recipe",
   "attributes": {
    "summary": "Eggs",
    "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
    "draft": false
   },
   "relationships": {
    "meal_category": {
     "data": {
      "id": "1000098",
      "type": "meal_category"
     }
    }
   }
  }
 ]
}
```

## `GET /hq/meals/sittings`
status [200, 304] · 7x · query `date_max`, `date_min`, `include`

**Response**
```json
{
 "data": [
  {
   "id": "30000122",
   "type": "meal_sitting",
   "attributes": {
    "summary": "Pizza",
    "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
    "note": null,
    "rrule": null,
    "draft": false,
    "recurring": false,
    "instances": [
     "2026-08-07"
    ]
   },
   "relationships": {
    "meal_category": {
     "data": {
      "id": "1000100",
      "type": "meal_category"
     }
    },
    "meal_recipe": {
     "data": {
      "id": "20000189",
      "type": "meal_recipe"
     }
    },
    "profiles": {
     "data": []
    }
   }
  },
  {
   "id": "30000129",
   "type": "meal_sitting",
   "attributes": {
    "summary": "Milk & Cereal",
    "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
    "note": "",
    "rrule": null,
    "draft": false,
    "recurring": false,
    "instances": [
     "2026-08-06"
    ]
   },
   "relationships": {
    "meal_category": {
     "data": {
      "id": "1000098",
      "type": "meal_category"
     }
    },
    "meal_recipe": {
     "data": {
      "id": "20000178",
      "type": "meal_recipe"
     }
    },
    "profiles": {
     "data": []
    }
   }
  }
 ],
 "included": [
  {
   "id": 
```

## `GET /hq/task_notification_settings`
status [200, 304] · 3x

**Response**
```json
{
 "data": {
  "task_due": {
   "enabled": true
  }
 }
}
```

## `GET /hq/frames/{frame}/lists/{id}`
status [200] · 3x

**Response**
```json
{
 "data": {
  "id": "1000004",
  "type": "list",
  "attributes": {
   "label": "Grocery List",
   "color": "#B6E085",
   "kind": "shopping",
   "hide_on_device": false,
   "draft": false,
   "default_grocery_list": true
  },
  "relationships": {
   "list_items": {
    "data": [
     {
      "id": "100000008",
      "type": "list_item"
     },
     {
      "id": "222853370",
      "type": "list_item"
     }
    ]
   }
  }
 },
 "meta": {
  "sections": [
   "Bakery",
   "Dairy"
  ]
 },
 "included": [
  {
   "id": "100000008",
   "type": "list_item",
   "attributes": {
    "id": 100000008,
    "label": "Milk",
    "status": "pending",
    "section": null,
    "position": 1,
    "created_at": "2026-08-07T03:45:57.318Z",
    "draft": false
   },
   "relationships": {
    "list": {
     "data": {
      "id": "1000004",
      "type": "list"
     }
    }
   }
  },
  {
   "id": "222853370",
   "type": "list_item",
   "attributes": {
    "id": 222853370,
    "label": "Cereal",
    "status": "pending",
    "section": "Pantry",
    "position": 3,
    "created_at": "2026-08-07T03:55:56.352Z",
    "draft": false
   },
   "relationships": {
    "list": {
     "data": {
      "id": "1000004",
      "type": "list"
     }
    }
   }
  }
 ]
}
```

## `GET /hq/meals/sittings/{id}/instances`
status [200] · 2x · query `date_max`, `date_min`, `include`

**Response**
```json
{
 "data": [
  {
   "id": "30000122",
   "type": "meal_sitting",
   "attributes": {
    "summary": "Pizza",
    "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
    "note": null,
    "rrule": null,
    "draft": false,
    "recurring": false,
    "instances": [
     "2026-08-07"
    ]
   },
   "relationships": {
    "meal_category": {
     "data": {
      "id": "1000100",
      "type": "meal_category"
     }
    },
    "meal_recipe": {
     "data": {
      "id": "20000189",
      "type": "meal_recipe"
     }
    },
    "profiles": {
     "data": []
    }
   }
  }
 ],
 "included": [
  {
   "id": "1000100",
   "type": "meal_category",
   "attributes": {
    "color": "#915EA1",
    "label": "Dinner",
    "enabled": true,
    "position": 2
   }
  },
  {
   "id": "20000189",
   "type": "meal_recipe",
   "attributes": {
    "summary": "Pizza",
    "description": "Ingredients:\n- 1 ball frozen pizza dough, thawed, or premade pizza crust\n- Jarred tomato or marinara sauce\n- Shredded mozzarella\n- Olive oil\n- Fresh basil leaves\n\nInstructions:\n1. Thaw dough and stretch into a round.\n2. Brush with olive oil, then spread sauce and scatter cheese, leaving a 1-inch border.\n3. Bake at 475\u00b0F for 12\u201315
```

## `POST /hq/meals/sittings/migrate`
status [200] · 4x

## `POST /hq/messages/{id}/acknowledge/{id}`
status [200] · 4x
