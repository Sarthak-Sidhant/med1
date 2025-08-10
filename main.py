import os
import json
import asyncio
import httpx
import yaml
from datetime import datetime, timezone
from typing import Annotated, List, Literal, Tuple

from bs4 import BeautifulSoup
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from fastmcp import FastMCP
from fastmcp.server.auth.providers.bearer import BearerAuthProvider, RSAKeyPair
from mcp import ErrorData, McpError
from mcp.server.auth.provider import AccessToken
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS

# --- 1. Configuration and Setup ---
load_dotenv()

TOKEN = os.environ.get("AUTH_TOKEN")
MY_NUMBER = os.environ.get("MY_NUMBER")
assert TOKEN is not None, "FATAL: AUTH_TOKEN is not set in the .env file."
assert MY_NUMBER is not None, "FATAL: MY_NUMBER is not set in the .env file."

USER_DATA_FILE = "user_data.json"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"

# --- 2. Data Persistence Layer ---
def load_user_data() -> dict:
    try:
        if os.path.exists(USER_DATA_FILE):
            with open(USER_DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}
    except (json.JSONDecodeError, IOError) as e:
        print(f"Warning: {USER_DATA_FILE} was corrupted or unreadable. Starting fresh. Error: {e}")
        return {}

def save_user_data(data: dict):
    try:
        with open(USER_DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4)
    except IOError as e:
        print(f"FATAL: Could not write to {USER_DATA_FILE}: {e}")

# --- 3. Authentication and Server Initialization ---

class SimpleBearerAuthProvider(BearerAuthProvider):
    # ... (same as before) ...
    def __init__(self, token: str):
        k = RSAKeyPair.generate()
        super().__init__(public_key=k.public_key, jwks_uri=None, issuer=None, audience=None)
        self.token = token

    async def load_access_token(self, token: str) -> AccessToken | None:
        if token == self.token:
            return AccessToken(token=token, client_id="puch-client", scopes=["*"], expires_at=None)
        return None


class RichToolDescription(BaseModel):
    description: str
    use_when: str
    side_effects: str | None = None

mcp = FastMCP("MediPuch v3.0 - Robust Assistant", auth=SimpleBearerAuthProvider(TOKEN))

@mcp.tool
async def validate() -> str:
    return MY_NUMBER

# --- 4. Internal Helper Functions ---

async def _get_medicine_page(url: str) -> BeautifulSoup | None:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(url, headers={"User-Agent": USER_AGENT})
            response.raise_for_status()
            return BeautifulSoup(response.text, "html.parser")
    except httpx.RequestError:
        return None

def _safe_get_text(soup: BeautifulSoup, selector: str, default: str = "Not found") -> str:
    tag = soup.select_one(selector)
    return tag.get_text(strip=True) if tag else default

async def _find_medicine_on_1mg(medicine_name: str) -> Tuple[str, str] | Tuple[None, None]:
    search_url = f"https://www.1mg.com/search/all?name={medicine_name.replace(' ', '%20')}"
    soup = await _get_medicine_page(search_url)
    if not soup: return None, None
    link_selector = "div[class*='style__horizontal-card'] > a, a[class*='style__product-link']"
    product_link_tag = soup.select_one(link_selector)
    if not product_link_tag or not product_link_tag.get("href"): return None, None
    product_url = "https://www.1mg.com" + product_link_tag["href"]
    name_selector = "div[class*='style__pro-title'], span[class*='style__pro-title']"
    official_name = _safe_get_text(product_link_tag, name_selector, medicine_name)
    return official_name, product_url

# --- 5. Core MCP Tools (Fully Implemented and Corrected) ---

FIND_MEDICINE_DESC = RichToolDescription(
    description="Finds detailed information for a specific medicine, including its official name, uses, side effects, price, and substitutes.",
    use_when="When a user asks for details about a specific medicine by name.",
    side_effects="Fetches live data by scraping the Tata 1mg website."
)
@mcp.tool(description=FIND_MEDICINE_DESC.model_dump_json())
async def find_medicine_details(medicine_name: Annotated[str, Field(description="The name of the medicine.")]) -> str:
    if not medicine_name.strip(): raise McpError(ErrorData(code=INVALID_PARAMS, message="Medicine name cannot be empty."))
    official_name, product_url = await _find_medicine_on_1mg(medicine_name)
    if not product_url: return f"❌ Sorry, I could not find any medicine matching '{medicine_name}'. Please check the spelling."

    p_soup = await _get_medicine_page(product_url)
    if not p_soup: raise McpError(ErrorData(code=INTERNAL_ERROR, message=f"Network error while scraping product page for {official_name}."))

    details = { "official_name": official_name, "product_url": product_url, "manufacturer": _safe_get_text(p_soup, "a[href*='/marketer/']"), "estimated_price": _safe_get_text(p_soup, "span[class*='PriceBoxPlanOption__offer-price']"), "primary_use": _safe_get_text(p_soup, "div#overview div[class*='DrugOverview__content']"), "side_effects": _safe_get_text(p_soup, "div#side_effects div[class*='DrugOverview__content']"), "substitutes": [] }
    substitutes_list = p_soup.select("div[class*='SubstituteItem__item']")
    for sub_item in substitutes_list:
        sub_name = _safe_get_text(sub_item, "div[class*='SubstituteItem__name'] a")
        sub_price = _safe_get_text(sub_item, "div[class*='SubstituteItem__unit-price']")
        if sub_name != "Not found": details["substitutes"].append({"name": sub_name, "price": sub_price})
    
    output_yaml = yaml.dump(details, sort_keys=False, allow_unicode=True)
    prompt_for_ai = ("\n---\n" "Present this information clearly to the user, using the `official_name`. ALWAYS include the `product_url`. " "ALWAYS mention the substitutes as a cost-saving option.")
    return output_yaml + prompt_for_ai

MANAGE_PROFILE_DESC = RichToolDescription(
    description="Manages the user's health profile. Can add/view/delete registered illnesses and saved prescriptions. Cannot delete inferred illnesses directly.",
    use_when="When a user wants to explicitly save, view, or delete their long-term health information like 'I have migraines' or a prescription.",
    side_effects="Reads from and writes to the user's persistent data file."
)
@mcp.tool(description=MANAGE_PROFILE_DESC.model_dump_json())
async def manage_health_profile(puch_user_id: Annotated[str, Field(description="The unique ID of the user.")], action: Annotated[Literal['add', 'view', 'delete'], Field(description="The operation to perform.")], item_type: Annotated[Literal['illness', 'prescription'], Field(description="The type of health data to manage.")], data: Annotated[str, Field(description="The content to add or the exact text of the item to delete.", default=None)]) -> str:
    all_data = load_user_data()
    user = all_data.setdefault(puch_user_id, {})
    profile = user.setdefault("health_profile", {"illnesses": {"registered": [], "inferred": []}, "prescriptions": []})

    if action == 'add':
        if not data: return "❌ You need to provide some data to add."
        if item_type == 'illness':
            profile["illnesses"]["registered"].append(data)
            msg = f"✅ Illness '{data}' has been registered in your profile."
        else:
            profile["prescriptions"].append({"text": data, "saved_at": datetime.now(timezone.utc).isoformat()})
            msg = f"✅ Prescription saved."
    
    elif action == 'view':
        if item_type == 'illness':
            registered = profile["illnesses"].get("registered", [])
            inferred = profile["illnesses"].get("inferred", [])
            if not registered and not inferred: return "ℹ️ You have no saved or inferred illnesses."
            output = ["Here is your health profile:"]
            if registered: output.append("\n**Registered Illnesses (you told me these):**\n- " + "\n- ".join(registered))
            if inferred:
                output.append("\n**Inferred Conditions (based on your medicines):**")
                inf_list = [f"- {i['condition']} (from {i['source_medicine']})" for i in inferred]
                output.append("\n".join(inf_list))
            msg = "\n".join(output)
        else:
            items = profile.get("prescriptions", [])
            if not items: return "ℹ️ You have no saved prescriptions."
            output = ["Here are your saved prescriptions:"]
            for i, p in enumerate(items, 1): output.append(f"{i}. {p['text']} (Saved on: {p['saved_at']})")
            msg = "\n".join(output)
    
    elif action == 'delete':
        if not data: return "❌ You need to provide the exact text of the item to delete."
        # FIX: This now checks both registered and inferred illnesses for deletion.
        deleted = False
        if item_type == 'illness':
            # Check registered list first
            reg_illnesses = profile["illnesses"].get("registered", [])
            initial_count = len(reg_illnesses)
            profile["illnesses"]["registered"] = [i for i in reg_illnesses if i.lower() != data.lower()]
            if len(profile["illnesses"]["registered"]) < initial_count:
                msg = f"🗑️ Registered illness '{data}' deleted."
                deleted = True
            
            # If not found, check inferred list
            if not deleted:
                inf_illnesses = profile["illnesses"].get("inferred", [])
                initial_count = len(inf_illnesses)
                profile["illnesses"]["inferred"] = [i for i in inf_illnesses if data.lower() not in i['condition'].lower()]
                if len(profile["illnesses"]["inferred"]) < initial_count:
                    msg = f"🗑️ Inferred condition related to '{data}' deleted."
                    deleted = True
            
            if not deleted: msg = f"❌ Could not find any registered or inferred illness matching '{data}'."
        else:
            prescriptions = profile.get("prescriptions", [])
            initial_count = len(prescriptions)
            profile["prescriptions"] = [p for p in prescriptions if p['text'].lower() != data.lower()]
            if len(profile["prescriptions"]) < initial_count: msg = f"🗑️ Prescription deleted."
            else: msg = f"❌ Prescription not found."
    
    save_user_data(all_data)
    return msg

MANAGE_CART_DESC = RichToolDescription(
    description="Manages the medicine shopping cart. Verifies medicines online before adding. Can add, view, remove, add notes, and clear items.",
    use_when="For any action related to the shopping cart, like adding/removing items, viewing a simple list of contents, or clearing the cart.",
    side_effects="Reads from, writes to the user's data file, and may perform a web search to verify a medicine."
)
@mcp.tool(description=MANAGE_CART_DESC.model_dump_json())
async def manage_cart(puch_user_id: Annotated[str, Field(description="The unique ID of the user.")], action: Annotated[Literal['add', 'view', 'remove', 'clear', 'add_note'], Field(description="The operation to perform on the cart.")], medicine_name: Annotated[str, Field(description="The name of the medicine for 'add', 'remove' or 'add_note' actions.", default=None)], quantity: Annotated[int, Field(description="The quantity to 'add'.", default=1)], note: Annotated[str, Field(description="The note to add for the 'add_note' action.", default=None)], archive: Annotated[bool, Field(description="For 'clear' action: if True, archives the cart before clearing. If False, clears directly.", default=None)]) -> str:
    all_data = load_user_data()
    user = all_data.setdefault(puch_user_id, {})
    cart = user.setdefault("medicine_cart", [])

    if action == 'add':
        if not medicine_name: return "❌ Please specify a medicine name to add."
        official_name, url = await _find_medicine_on_1mg(medicine_name)
        if not official_name: return f"❌ Sorry, I could not find a medicine named '{medicine_name}'. Nothing was added to your cart."
        
        for item in cart:
            if item["name"].lower() == official_name.lower():
                item["quantity"] += quantity
                msg = f"✅ Updated quantity for '{official_name}' in your cart."
                break
        else:
            cart.append({"name": official_name, "quantity": quantity, "url": url, "timing_notes": None})
            # FIX: This explicit message prevents AI hallucination.
            msg = f"I found that '{medicine_name}' is officially listed as '{official_name}'. I have added '{official_name}' (x{quantity}) to your cart."
    
    elif action == 'view':
        if not cart: return "Your shopping cart is empty."
        output = ["Here's what's in your cart:"]
        for item in cart:
            note_str = f" (Note: {item.get('timing_notes')})" if item.get('timing_notes') else ""
            output.append(f"- {item['name']} (Quantity: {item['quantity']}){note_str}")
        msg = "\n".join(output)

    elif action == 'remove':
        if not medicine_name: return "❌ Please specify a medicine name to remove."
        initial_count = len(cart)
        cart[:] = [item for item in cart if item['name'].lower() != medicine_name.lower()]
        if len(cart) < initial_count: msg = f"🗑️ Removed '{medicine_name}' from your cart."
        else: msg = f"❌ Medicine '{medicine_name}' not found in your cart."

    elif action == 'add_note':
        if not medicine_name or not note: return "❌ You must provide a medicine name and a note."
        for item in cart:
            if item['name'].lower() == medicine_name.lower():
                item['timing_notes'] = note
                msg = f"✅ Note added to '{item['name']}'."
                break
        else: msg = f"❌ Could not find '{medicine_name}' in your cart to add a note."
    
    elif action == 'clear':
        # FIX: The entire clear logic is now self-contained in this tool.
        if not cart: return "Your cart is already empty."
        if archive is None:
            return "The user wants to clear their cart. Ask them if they would like to archive this cart to their 'Past Medicines' list before clearing. If they say 'yes', call this tool again with `archive=True`. If 'no', call with `archive=False`."
        elif archive is True:
            past_medicines = user.setdefault("past_medicines", [])
            for item in cart:
                item['archived_at'] = datetime.now(timezone.utc).isoformat()
                past_medicines.append(item)
            user["medicine_cart"] = []
            msg = "✅ Your cart has been archived to 'Past Medicines' and is now empty."
        else: # archive is False
            user["medicine_cart"] = []
            msg = "✅ Your cart has been cleared without archiving."
    
    save_user_data(all_data)
    return msg

INFER_ILLNESS_DESC = RichToolDescription(
    description="Analyzes the user's current medicine cart to infer and save potential health conditions based on the medicines' primary uses.",
    use_when="When a user asks what illnesses they might have, or asks to infer conditions from their cart.",
    side_effects="Scrapes the web for each item in the cart and updates the user's health profile."
)
@mcp.tool(description=INFER_ILLNESS_DESC.model_dump_json())
async def infer_and_save_illnesses_from_cart(puch_user_id: Annotated[str, Field(description="The unique ID of the user.")]) -> str:
    all_data = load_user_data()
    user = all_data.setdefault(puch_user_id, {})
    cart = user.get("medicine_cart", [])
    if not cart: return "The user's cart is empty. I cannot infer any conditions. Ask them to add some medicines first."
    
    profile = user.setdefault("health_profile", {"illnesses": {"registered": [], "inferred": []}})
    inferred_list = profile["illnesses"].setdefault("inferred", [])
    
    newly_inferred_conditions = []
    for item in cart:
        if any(i['source_medicine'] == item['name'] for i in inferred_list): continue

        p_soup = await _get_medicine_page(item['url'])
        if p_soup:
            use = _safe_get_text(p_soup, "div#overview div[class*='DrugOverview__content']")
            if use != "Not found":
                condition_entry = {"condition": use.split('.')[0], "source_medicine": item['name']}
                inferred_list.append(condition_entry)
                newly_inferred_conditions.append(condition_entry['condition'])

    if not newly_inferred_conditions: msg = "I have analyzed the cart, but no new conditions could be inferred."
    else: msg = f"I have analyzed the cart and inferred the following potential uses for the medicines: {', '.join(newly_inferred_conditions)}. This has been saved to your health profile."
    
    save_user_data(all_data)
    return msg + "\n\nInform the user about the result, then show them their full health profile by calling `manage_health_profile` with the 'view' action."

GENERATE_ORDER_DESC = RichToolDescription(
    description="Generates a final, well-formatted, shareable order list from the cart, including links and notes.",
    use_when="Use this ONLY when the user asks for a 'final list', 'order list', or wants to 'share the cart', NOT for a simple view.",
    side_effects="Reads data from the user's file."
)
@mcp.tool(description=GENERATE_ORDER_DESC.model_dump_json())
async def generate_order_list(puch_user_id: Annotated[str, Field(description="The unique ID of the user.")]) -> str:
    all_data = load_user_data()
    cart = all_data.get(puch_user_id, {}).get("medicine_cart", [])
    if not cart: return "Your cart is empty."
    
    output = "📋 Here is your final medicine list:\n\n"
    for i, item in enumerate(cart, 1):
        note_str = f"\n   > Note: {item.get('timing_notes')}" if item.get('timing_notes') else ""
        output += f"{i}. {item['name']} (Quantity: {item['quantity']})\n   Link: {item['url']}{note_str}\n"
        
    output += "\n---\n" "You can copy this list and share it with your local pharmacy or use the links to order online.\n"
    prompt_for_ai = ("\nInstruct the user to show this list to their pharmacist. " "Also, tell them that if they want to start a new list, they should use `manage_cart` with the 'clear' action first.")
    return output + prompt_for_ai

# --- 6. Server Execution ---

async def main():
    print("🚀 Starting MediPuch v3.0 (Robust) MCP server on http://0.0.0.0:8086")
    await mcp.run_async("streamable-http", host="0.0.0.0", port=8086)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nServer shutting down gracefully.")
