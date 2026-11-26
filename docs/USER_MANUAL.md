# How to use Outcalling

This guide is for scheduling calls and running them in bulk. The agent speaks. You are not connected to the call.

## Contents

1. [Upload the Excel sheet](#1-upload-the-excel-sheet)
2. [Schedule one call](#2-schedule-one-call)
3. [Schedule bulk calls](#3-schedule-bulk-calls)
4. [See how the calls went](#4-see-how-the-calls-went)
5. [Do-not-call list](#5-do-not-call-list)

## 1. Upload the Excel sheet

**Where:** Contacts, then **Import**.

The file can be Excel (`.xlsx` or `.xls`) or CSV. The first row must be the column names. Up to 50,000 rows.

### Columns the sheet should have

Two columns are required. The others are used when they are in the file.

| Put this in the header | Required | Example |
| --- | --- | --- |
| First name | Yes | Priya |
| Phone | Yes | 0491 570 156 or +61 491 570 156 |
| Last name | No | Nair |
| Email | No | priya@example.com |
| Address | No | 12 King St, Melbourne |
| Customer ID | No | AGM-1042 |
| Time zone | No | Australia/Melbourne |
| Country | No | AU |

These other header names are also recognised:

- First name: `First Name`, `Given Name`
- Last name: `Last Name`, `Surname`
- Phone: `Phone Number`, `Mobile`, `Telephone`
- Email: `Email Address`
- Customer ID: `ID`, `Contact ID`, `Reference`

Any other column is kept and the agent can say it. `Installation date` becomes `{{installation_date}}`. `Product installed` becomes `{{product_installed}}`. The name is the header, in lower case, with spaces turned into `_`.

In the script, use the name in double braces. The agent is given the contact's real value for that call. These names are always available:

| In the script | What the agent receives |
| --- | --- |
| `{{first_name}}` | The First name cell, exactly as imported. Put one given name in that cell. "Kiva and Lim" or a surname in First name is spoken that way. |
| `{{last_name}}` | Last name |
| `{{full_name}}` | First and last name |
| `{{phone}}` | The number being called, such as +61 491 570 156 |
| `{{phone_last_digits}}` | The last digits of that number. Use this when the script should say the last digits. Do not ask the agent to work them out from the full number. |
| `{{email}}` | Email |
| `{{address}}` | Address |
| `{{timezone}}` | Time zone |

On a call process, the buttons under the script insert these names, including any extra columns already imported.

### Local numbers

If the phone numbers look like `0491 570 156`, choose **Australia** under **Country for local-format numbers** before you import.

If the numbers already start with `+61`, the country choice is ignored.

### After you click Import

The screen shows three counts:

- **Added.** New contacts.
- **Updated.** A row matched a contact already in the list (same customer ID) and refreshed it.
- **Skipped.** The row could not be used. The reason is listed under **Rows needing attention**, with the row number.

A contact can be added and still show as **cannot be called**. The number could not be read. Campaigns skip that person until the number is corrected.

## 2. Schedule one call

**Where:** Place a call.

Use this when you want one number called now.

1. Search for the contact, or type the number. `+61 491 570 156` is the safest form.
2. Leave **Call process** on the default, unless this call needs a different script.
3. If you typed a number instead of picking a contact, enter the first name and last name. The agent uses them.
4. Click **Send the agent**.

The call appears in **Call history**. A number on the do-not-call list is refused. A call that never connects is not charged.

## 3. Schedule bulk calls

**Where:** Campaigns.

A campaign calls many contacts from the Excel list, on the days and hours you set, at the pace you set. It is created paused. Nobody is called until you start it.

### Create the campaign

A supervisor clicks **New campaign**.

| Field | What to enter |
| --- | --- |
| Name | A name you will recognise, for example `March installation checks`. |
| Description | Optional. |
| Voice provider | Leave the one already selected. |
| Call process | Leave **Use the default process**, unless this batch needs a different script. |
| Calls from / Calls until | The daily window. Each person is called in their own time zone. The starting window is 9:00 to 20:00. |
| Days | The days they may be called. Monday to Friday is the start. |
| Concurrent calls | How many calls can be on the phone at the same time. Starts at 5. |
| Calls per minute | How fast new calls start. Starts at 20. |
| Attempts per contact | How many times one person can be tried. Starts at 3. |

Click **Create campaign**.

### Put the Excel contacts on it

On the campaign page, click **Add contacts** and choose the people from the list you imported. Only contacts with a usable phone number are called. Anyone on the do-not-call list is refused.

### Start and pause

- **Start calling** begins the batch. Calls go out only inside the hours and days you set.
- **Pause** stops new calls. A call already in progress is allowed to finish.
- The page shows how many contacts are in the batch, how many calls have been made, the connect rate, and how many are left.
- Each contact has a state, so you can see who is waiting, who was reached, and who was skipped.

To run another batch later, create another campaign, or pause this one, add more contacts, and start it again.

## 4. See how the calls went

**Where:** Call history. The **Dashboard** is the summary for the last 7, 30, or 90 days.

Open a call to see the outcome, the length, the transcript, the summary, the recording when one was sent, and **What the agent found out**.

**Refresh from provider** asks again for a result that has not arrived yet.

## 5. Do-not-call list

**Where:** Do-not-call list.

Add a number here when someone must not be called. Campaigns and single calls both refuse that number.

## The script the agent follows

**Where:** Call processes.

You do not need to change this for a normal batch. The default process is already the installation-verification agent. A campaign or a single call uses it when **Call process** is left on the default.

A supervisor can open it to read the script, or create another process when a different kind of call is needed. The fields are the name, the opening line, the purpose, the script, and the answers the agent must collect. A process can collect up to 60 answers. The guidance on each answer can be up to 2,000 characters.

After the person answers and says something, the agent starts with the opening line. It does not talk while the phone is still ringing. If the person goes quiet, the agent asks "Are you still there?" and waits before ending. If the agent says goodbye, the call ends. A person can interrupt the agent; a short noise does not cut the agent off.

To have the call passed to a person, set **Hand off to a person** on the process and describe when to use it, for example when the customer asks to speak to someone. "Stop calling me" is handled by adding the number under **Do-not-call list**, or by a rule that does that when a call ends. There is no separate switch that books a callback from a phrase.

The pause before each reply is the time the agent takes to decide what to say. It is usually a couple of seconds. Voice, language and pace are the **Voice** setting on the process, when a voice has been connected.
