# The phone app's API client, extracted from the web build

134 method+path pairs, with the body field names the app actually sends.

**Source: `https://ourskylight.com`, which is an Expo *web* build of the same
React Native app.** The same codebase that ships to Android as Hermes bytecode
ships to the browser as readable JavaScript — so the API client that took a
mitmproxy rig and an emulator to observe is simply *there*, in
`/_expo/static/js/web/index-*.js`, public and uncredentialed.

This is the strongest of the three sources and it should be the first stop:

| source | proves | costs |
|---|---|---|
| this file | what the app **sends** | one `curl` |
| `MOBILE-API.md` | what the app sent **on the screens driven** | emulator + mitmproxy |
| `MOBILE-API-WRITES.md` | what the server **accepts** | a live account, and writes to it |

Regenerate with `tools/extract-web-api-client.py` after downloading the bundle.
The hashed filename changes on every deploy; read it out of the page source.

Paths are relative to the API base, so `/frames/{}/…` is `/api/frames/{id}/…`.
`{}` is an interpolated id. A body column shows the literal object's keys where
the call site builds one inline; a bare identifier means it passes a variable
through and the keys are one indirection away in the bundle.

134 distinct method+path pairs in the app's API client

  GET    /assistant_households/{}                              
  POST   /assistant_households/{}/ping                         
  GET    /frames/{}                                            
  PUT    /frames/{}                                            Object.assign({},void 0!==
  POST   /frames/{}/activation_code                            
  GET    /frames/{}/albums                                     
  POST   /frames/{}/albums                                     {title,frameId,albumId,attributes…}
  POST   /frames/{}/albums/add_to                              {album_ids,message_ids,frameId…}
  POST   /frames/{}/albums/remove_from                         {album_ids,message_ids,frameId…}
  DELETE /frames/{}/albums/{}                                  
  PATCH  /frames/{}/albums/{}                                  n
  GET    /frames/{}/albums/{}/messages/all_ids                 
  POST   /frames/{}/assistant_household                        {tos_accepted…}
  GET    /frames/{}/auto_creation_intents                      
  POST   /frames/{}/auto_creation_intents                      {engine,text,meal_category_id,created_via…}
  GET    /frames/{}/auto_creation_intents/{}                   
  POST   /frames/{}/auto_creation_intents/{}/approve_draft     
  POST   /frames/{}/auto_creation_intents/{}/created_events/bulk_approve {ids…}
  GET    /frames/{}/auto_creation_intents/{}/created_items     
  GET    /frames/{}/auto_creation_intents/{}/created_list_items 
  POST   /frames/{}/auto_creation_intents/{}/created_list_items/bulk_approve {ids…}
  GET    /frames/{}/auto_creation_intents/{}/created_lists     
  POST   /frames/{}/auto_creation_intents/{}/created_meals/bulk_approve {ids…}
  POST   /frames/{}/auto_creation_intents/{}/created_recipes/bulk_approve {ids…}
  POST   /frames/{}/auto_creation_intents/{}/retry_draft       
  POST   /frames/{}/auto_creation_intents/{}/undo              
  POST   /frames/{}/calendar_events                            {summary,kind,category_ids,starts_at,ends_at,all_day,rrule…}
  GET    /frames/{}/calendar_events/recent_invited_emails      
  DELETE /frames/{}/calendar_events/{}                         {apply_to,frameId…}
  PUT    /frames/{}/calendar_events/{}                         {summary,category_ids,starts_at,ends_at,all_day,invited_emails…}
  GET    /frames/{}/calendars                                  
  POST   /frames/{}/calendars/apple                            {email,app_specific_password…}
  GET    /frames/{}/calendars/{}                               
  PUT    /frames/{}/calendars/{}                               {active_calendars,frameId…}
  GET    /frames/{}/categories                                 
  POST   /frames/{}/categories                                 Object.assign({},p,{select
  DELETE /frames/{}/categories/{}                              {reassign_to_category_id…}
  GET    /frames/{}/categories/{}                              
  PUT    /frames/{}/categories/{}                              Object.assign({},o,{select
  GET    /frames/{}/categories/{}/buddy_character              
  PUT    /frames/{}/categories/{}/buddy_character              u
  PUT    /frames/{}/categories/{}/family_member                Object.assign({},c
  PUT    /frames/{}/categories/{}/source_calendar_categorizations {categorizations,t,default…}
  POST   /frames/{}/chores/create_multiple                     t
  DELETE /frames/{}/chores/destroy_multiple                    {ids…}
  DELETE /frames/{}/chores/{}                                  {apply_to,apply_to_profiles…}
  PUT    /frames/{}/chores/{}                                  Object.assign({},o,{apply_
  PUT    /frames/{}/chores/{}/completions                      {status,instance_date,instance_time,category_id,completed_on…}
  POST   /frames/{}/chores/{}/move                             {position…}
  POST   /frames/{}/copy_to_frames                             {message_ids,new_frame_ids,frameId…}
  GET    /frames/{}/devices                                    
  POST   /frames/{}/devices                                    {name,category_id,role,deviceName…}
  DELETE /frames/{}/devices/{}                                 
  GET    /frames/{}/devices/{}                                 
  PUT    /frames/{}/devices/{}                                 {brightness,sleep_mode_on,show_heart,blur_effect,start_sound…}
  POST   /frames/{}/devices/{}/activation_code                 
  GET    /frames/{}/devices/{}/alarms                          
  POST   /frames/{}/devices/{}/alarms                          c
  DELETE /frames/{}/devices/{}/alarms/{}                       
  PATCH  /frames/{}/devices/{}/alarms/{}                       n
  POST   /frames/{}/devices/{}/authorize                       {user_code…}
  POST   /frames/{}/devices/{}/reset                           
  POST   /frames/{}/devices/{}/{}                              
  GET    /frames/{}/event_notification_settings                
  PUT    /frames/{}/event_notification_settings                {on_time,early,early_minutes_before…}
  POST   /frames/{}/hide                                       
  GET    /frames/{}/household_config                           
  PATCH  /frames/{}/household_config                           o
  GET    /frames/{}/lists                                      
  POST   /frames/{}/lists                                      t
  DELETE /frames/{}/lists/{}                                   
  GET    /frames/{}/lists/{}                                   
  PUT    /frames/{}/lists/{}                                   n
  GET    /frames/{}/lists/{}/list_items                        
  POST   /frames/{}/lists/{}/list_items                        n
  DELETE /frames/{}/lists/{}/list_items/bulk_destroy           void 0,{data:JSON.stringif
  PUT    /frames/{}/lists/{}/list_items/bulk_update_section    {item_ids,section…}
  DELETE /frames/{}/lists/{}/list_items/{}                     
  PUT    /frames/{}/lists/{}/list_items/{}                     l
  POST   /frames/{}/lists/{}/list_items/{}/move                {after_item_id,l,frameId…}
  GET    /frames/{}/meals/categories                           
  PATCH  /frames/{}/meals/categories/{}                        n
  GET    /frames/{}/meals/recipes                              
  POST   /frames/{}/meals/recipes                              {meal_category_id,summary,description…}
  GET    /frames/{}/meals/recipes/{}                           
  PATCH  /frames/{}/meals/recipes/{}                           {meal_category_id,summary,description…}
  POST   /frames/{}/meals/recipes/{}/add_to_grocery_list       {draft…}
  POST   /frames/{}/meals/sittings/migrate                     
  GET    /frames/{}/messages                                   {page_token,frameId,messageIds…}
  DELETE /frames/{}/messages/destroy_multiple                  {message_ids,frameId,messageIds…}
  DELETE /frames/{}/messages/{}                                
  GET    /frames/{}/messages/{}                                
  GET    /frames/{}/messages/{}/all_likes                      
  PUT    /frames/{}/messages/{}/caption                        {caption,frameId,messageId…}
  POST   /frames/{}/messages/{}/comments                       {body,frameId,messageId…}
  DELETE /frames/{}/messages/{}/comments/{}                    
  DELETE /frames/{}/messages/{}/likes                          
  POST   /frames/{}/messages/{}/likes                          
  GET    /frames/{}/month_in_review                            
  GET    /frames/{}/nudges                                     
  POST   /frames/{}/nudges                                     n,{headers:{'Content-Type'
  PATCH  /frames/{}/nudges/{}                                  n
  DELETE /frames/{}/nudges/{}{}                                
  POST   /frames/{}/onboarding/complete                        
  PUT    /frames/{}/profile                                    {name,birthday,frameId…}
  PUT    /frames/{}/purchase_metadata                          {marketing_channel,sales_channel…}
  PUT    /frames/{}/rename                                     {name,frameId,openToPublic…}
  GET    /frames/{}/reward_points                              
  POST   /frames/{}/reward_points                              {category_ids,points,frameId,rewardId…}
  POST   /frames/{}/rewards                                    s
  DELETE /frames/{}/rewards/{}                                 
  GET    /frames/{}/rewards/{}                                 
  PATCH  /frames/{}/rewards/{}                                 t
  POST   /frames/{}/rewards/{}/redeem                          
  POST   /frames/{}/rewards/{}/unredeem                        
  POST   /frames/{}/share_token_redemptions                    {share_token,frameId…}
  GET    /frames/{}/source_calendars                           
  POST   /frames/{}/source_calendars/set_default_for_new_events {id,frameId,email,redirectUrl…}
  DELETE /frames/{}/source_calendars/{}                        
  GET    /frames/{}/source_calendars/{}                        
  PUT    /frames/{}/source_calendars/{}                        t
  PUT    /frames/{}/source_calendars/{}/source_calendar_categorizations {categorizations…}
  GET    /frames/{}/task_box/items                             
  DELETE /frames/{}/task_box/items/{}                          
  PATCH  /frames/{}/task_box/items/{}                          t
  GET    /frames/{}/task_notification_settings                 
  PATCH  /frames/{}/task_notification_settings                 n
  POST   /frames/{}/transfer_to_new_user                       {email,name,birthday,frameId…}
  GET    /frames/{}/users                                      
  POST   /frames/{}/users                                      {email,deviceId,userId…}
  DELETE /frames/{}/users/{}                                   
  POST   /frames/{}/users/{}/approve                           
  GET    /frames/{}/webcal_accounts                            
  POST   /frames/{}/webcal_accounts                            {sync_url,frameId…}
