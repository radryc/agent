import { X } from "lucide-react";
import SkillsPage from "../../pages/SkillsPage";

interface SkillBuilderDrawerProps {
  open: boolean;
  onClose: () => void;
}

export default function SkillBuilderDrawer({ open, onClose }: SkillBuilderDrawerProps) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/60">
      <div className="relative flex h-full w-full max-w-4xl flex-col bg-dark-900 border-l border-dark-600 shadow-2xl">
        <button
          type="button"
          onClick={onClose}
          aria-label="Close Skill Builder"
          className="absolute right-4 top-4 z-10 rounded-lg border border-dark-600 bg-dark-800 p-1.5 text-gray-300 hover:bg-dark-700"
        >
          <X size={16} />
        </button>
        <div className="flex-1 overflow-y-auto">
          <SkillsPage />
        </div>
      </div>
    </div>
  );
}
