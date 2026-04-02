import json
import re

def extract_plant_values(metadata_file, output_file="plant_medicinal_values.json"):
    """
    Extract medicinal values and properties for each plant from the metadata.
    
    Args:
        metadata_file: Path to your existing plant metadata JSON file
        output_file: Path to save the extracted medicinal values
    """
    # Load your metadata
    with open(metadata_file, 'r', encoding='utf-8') as f:
        plant_data = json.load(f)
    
    # Dictionary to store medicinal value info
    medicinal_values = {}
    
    # Process each plant
    for scientific_name, plant_info in plant_data.items():
        if "Giá trị" not in plant_info:
            continue
            
        value_text = plant_info["Giá trị"]
        vietnamese_name = plant_info.get("Tên tiếng Việt", "").split(";")[0].strip()
        
        # Extract medicinal information
        medicinal_info = {
            "scientific_name": scientific_name,
            "vietnamese_name": vietnamese_name,
            "conditions_treated": [],
            "plant_parts": [],
            "preparation_methods": [],
            "properties": [],
            "raw_value_text": value_text
        }
        
        # Extract properties first (tác dụng)
        property_patterns = [
            r"có tác dụng\s+([^,.;]+)",
            r"có công dụng\s+([^,.;]+)",
            r"tác dụng\s+([^,.;]+)",
            r"tính\s+([^,.;]+)",
            r"vị\s+([^,.;]+)"
        ]
        
        for pattern in property_patterns:
            matches = re.findall(pattern, value_text)
            for match in matches:
                # Clean up the match and add if not empty
                clean_match = match.strip()
                if clean_match and clean_match not in medicinal_info["properties"]:
                    medicinal_info["properties"].append(clean_match)
        
        # Extract conditions - handle various patterns
        
        # Pattern 1: Basic "chữa/trị" patterns
        condition_patterns = [
            r"chữa\s+([^,.;]+)",
            r"trị\s+([^,.;]+)",
            r"điều trị\s+([^,.;]+)",
            r"trị liệu\s+([^,.;]+)",
            r"dùng cho\s+([^,.;]+)"
        ]
        
        for pattern in condition_patterns:
            matches = re.findall(pattern, value_text)
            for match in matches:
                clean_match = match.strip()
                if clean_match and clean_match not in medicinal_info["conditions_treated"]:
                    medicinal_info["conditions_treated"].append(clean_match)
        
        # Pattern 2: "Thường dùng chữa:" followed by numbered or semicolon list
        list_patterns = [
            r"Thường dùng chữa:\s*(.*?)(?=\.|$)",
            r"Thường dùng:\s*(.*?)(?=\.|$)",
            r"Dùng chữa:\s*(.*?)(?=\.|$)",
            r"Dùng trị:\s*(.*?)(?=\.|$)"
        ]
        
        for pattern in list_patterns:
            matches = re.findall(pattern, value_text)
            for match in matches:
                # Check if it's a numbered list
                if re.search(r'\d+\.', match):
                    # Split by numbered items
                    numbered_items = re.split(r'\s*\d+\.\s*', match)
                    # Remove empty items
                    numbered_items = [item.strip() for item in numbered_items if item.strip()]
                    medicinal_info["conditions_treated"].extend(numbered_items)
                else:
                    # Split by semicolons or similar
                    items = re.split(r'[;,]', match)
                    medicinal_info["conditions_treated"].extend([item.strip() for item in items if item.strip()])
        
        # Pattern 3: Extract from a bulleted or semicolon list after "chữa:"
        bullet_pattern = r"chữa:\s*((?:[^.]*?(?:;|,|\d\.)[^.]*)+)"
        bullet_matches = re.findall(bullet_pattern, value_text, re.IGNORECASE)
        
        for match in bullet_matches:
            # Split by semicolons, commas, or numbered bullets
            items = re.split(r'[;,]|\d\.', match)
            for item in items:
                clean_item = item.strip()
                if clean_item and clean_item not in medicinal_info["conditions_treated"]:
                    medicinal_info["conditions_treated"].append(clean_item)
        
        # Pattern 4: Specific disease patterns
        disease_patterns = [
            r"(?:điều trị|chữa|trị)?\s*((?:viêm|đau|sưng|phù|ho|sốt|cảm|tiêu chảy|táo bón|mụn nhọt|chảy máu|xuất huyết)[^,.;]*)"
        ]
        
        for pattern in disease_patterns:
            matches = re.findall(pattern, value_text)
            for match in matches:
                clean_match = match.strip()
                if clean_match and clean_match not in medicinal_info["conditions_treated"]:
                    medicinal_info["conditions_treated"].append(clean_match)
        
        # Extract plant parts used
        part_patterns = [
            r"(Quả|Thân cây|Rễ|Lá|Hoa|Hạt|Vỏ|Củ|Nhựa|Búp|Cành|Thân|Toàn cây)\s+([^,.;]*)(chữa|trị|có tác dụng|dùng|sử dụng)",
            r"(Quả|Thân cây|Rễ|Lá|Hoa|Hạt|Vỏ|Củ|Nhựa|Búp|Cành|Thân|Toàn cây)\s+(?:[^,.;]{0,40})"
        ]
        
        for pattern in part_patterns:
            matches = re.findall(pattern, value_text)
            for match in matches:
                part = match[0] if isinstance(match, tuple) else match
                if part and part not in medicinal_info["plant_parts"]:
                    medicinal_info["plant_parts"].append(part)
        
        # Extract preparation methods
        prep_patterns = [
            r"(sắc)",
            r"(nấu)",
            r"(ngâm)",
            r"(giã)",
            r"(phơi khô)",
            r"(nấu canh)",
            r"(hãm trà)",
            r"(nướng)",
            r"(xay nhỏ)",
            r"(đắp ngoài)",
            r"(nhai)",
            r"(ép lấy nước)",
            r"(chiết xuất)",
            r"(nghiền)",
            r"(sao vàng)"
        ]
        
        for pattern in prep_patterns:
            if re.search(pattern, value_text, re.IGNORECASE):
                method = re.search(pattern, value_text, re.IGNORECASE).group(1)
                if method and method not in medicinal_info["preparation_methods"]:
                    medicinal_info["preparation_methods"].append(method)
        
        # Store the extracted info
        medicinal_values[scientific_name] = medicinal_info
    
    # Save to file with proper UTF-8 encoding
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(medicinal_values, f, ensure_ascii=False, indent=2)
    
    print(f"Extracted medicinal values for {len(medicinal_values)} plants to {output_file}")
    return output_file

# Run the extraction
if __name__ == "__main__":
    metadata_file = "merge_metadata.json"
    output_file = "plant_medicinal_values.json"
    extract_plant_values(metadata_file, output_file)