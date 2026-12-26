/**
 * Значок категории по коду. `category_icon_url` API указывает на CDN банка,
 * которого на стенде нет, поэтому страница рисует свои.
 */
import {
  Armchair, Baby, BookOpen, Bus, BusFront, Camera, Car, Clapperboard, Croissant, Fuel, Gift,
  GraduationCap, Handshake, HeartHandshake, HeartPulse, Hospital, Hotel, House, Laptop, Palette,
  PawPrint, Phone, Pill, Plane, Refrigerator, Sandwich, Scissors, Send, Shirt, ShoppingBasket,
  Smile, Sparkles, Stethoscope, Store, Tag, ToyBrick, Utensils, WashingMachine,
  Wrench, Zap, CarTaxiFront,
  type LucideIcon,
} from "lucide-react";

const ICONS: Partial<Record<string, LucideIcon>> = {
  "5411": ShoppingBasket, "5499": ShoppingBasket, "5812": Utensils, "5814": Sandwich,
  "5541": Fuel, "5912": Pill, "5311": Store, "5651": Shirt, "5732": Laptop, "5942": BookOpen,
  "5462": Croissant, "4111": Bus, "4121": CarTaxiFront, "4131": BusFront, "4814": Phone,
  "4829": Send, "4900": Zap, "7832": Clapperboard, "7011": Hotel, "7299": Sparkles,
  "7211": WashingMachine, "7230": Scissors, "7538": Wrench, "8011": Stethoscope, "8021": Smile,
  "8062": Hospital, "8099": HeartPulse, "8211": GraduationCap, "8398": HeartHandshake,
  "8999": Handshake, "5995": PawPrint, "5970": Palette, "5945": ToyBrick, "5947": Gift,
  "5946": Camera, "5641": Baby, "5611": Shirt, "5621": Shirt, "5691": Shirt, "5712": Armchair,
  "5722": Refrigerator, "5200": House, "5599": Car, "5331": Store, "5300": Store,
  "5933": Tag, "4511": Plane,
};

export default ICONS;
